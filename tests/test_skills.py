from __future__ import annotations

import argparse
import json
import re
import shlex
from pathlib import Path

import pytest

from git_tree._skills import RETIRED_SKILLS, _bundled_skills
from git_tree.cli import _build_parser, main

SKILL_NAMES = {"git-tree"}
FORBIDDEN_OUTSIDE_SKILLS = ("pr-description", "handoff")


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

    def test_listing_reports_foreign_entry(self, capsys, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        foreign = tmp_path / ".claude/skills/git-tree"
        foreign.mkdir(parents=True)
        main(["--json", "skills"])
        data = json.loads(capsys.readouterr().out)
        assert set(data) == {"command", "ok", "skills", "destinations"}
        states = {d["path"]: d["state"] for d in data["destinations"]}
        assert states[str(foreign)] == "occupied"
        assert states[str(tmp_path / ".agents/skills/git-tree")] == "not_installed"

    def test_human_listing_shows_install_hint_only_when_not_installed(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        custom = tmp_path / "custom"
        main(["skills", "--dir", str(custom)])
        before = capsys.readouterr()
        assert "Install with: git tree install skills" in before.out
        assert before.err == ""

        main(["install", "skills", "--dir", str(custom)])
        capsys.readouterr()
        main(["skills", "--dir", str(custom)])
        after = capsys.readouterr()
        assert "[installed]" in after.out
        assert "Install with: git tree install skills" not in after.out
        assert after.err == ""

        occupied = tmp_path / "occupied"
        (occupied / "git-tree").mkdir(parents=True)
        main(["skills", "--dir", str(occupied)])
        occ_out = capsys.readouterr()
        assert "[occupied]" in occ_out.out
        assert "Install with: git tree install skills" not in occ_out.out
        assert occ_out.err == ""

        home = tmp_path / "home"
        (home / ".claude/skills/git-tree").mkdir(parents=True)
        monkeypatch.setattr(Path, "home", lambda: home)
        main(["skills"])
        mixed = capsys.readouterr()
        assert "[occupied]" in mixed.out
        assert "[not_installed]" in mixed.out
        assert "Install with: git tree install skills" in mixed.out
        assert mixed.err == ""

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
        """Every `git tree ...` invocation across all bundled markdown files parses."""
        parser = _build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        valid = set(sub.choices)
        found = 0
        for source in _bundled_skills():
            for md in sorted(source.glob("*.md")):
                found += _assert_documented_commands_parse(md, parser, valid)
        assert found > 10

    def test_indented_fence_invalid_command_is_caught(self, tmp_path: Path) -> None:
        """Indented fenced code blocks are parsed so invalid invocations cannot escape."""
        md = tmp_path / "topic.md"
        md.write_text(
            "1. Run:\n\n   ```sh\n   git tree branch <path> <name> --not-a-real-flag\n   ```\n"
        )
        parser = _build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        valid = set(sub.choices)
        assert _invocations(md) == [["branch", "<path>", "<name>", "--not-a-real-flag"]]
        with pytest.raises(AssertionError, match="--not-a-real-flag"):
            _assert_documented_commands_parse(md, parser, valid)

    def test_router_and_topic_references_resolve(self) -> None:
        """Router lists every topic file and every cross-topic reference resolves."""
        for source in _bundled_skills():
            all_md = {p.name for p in source.glob("*.md")}
            topics = all_md - {"SKILL.md"}
            assert topics, f"{source.name}: expected topic files alongside SKILL.md"
            router_text = (source / "SKILL.md").read_text()
            router_refs = {
                m.group(1) for m in re.finditer(r"\b([A-Za-z0-9_-]+\.md)\b", router_text)
            }
            assert router_refs == topics
            for md in sorted(source.glob("*.md")):
                for ref in re.findall(r"\b([A-Za-z0-9_-]+\.md)\b", md.read_text()):
                    assert ref in all_md, f"{md.name}: broken markdown reference {ref}"

    def test_bundled_files_avoid_dashes_and_foreign_or_retired_skill_names(self) -> None:
        """No bundled skill file uses em/en dashes, outside skill names, or retired names."""
        for source in _bundled_skills():
            for md in sorted(source.glob("*.md")):
                text = md.read_text()
                assert "\u2014" not in text, f"{md.name}: contains em dash"
                assert "\u2013" not in text, f"{md.name}: contains en dash"
                lower = text.lower()
                for forbidden in FORBIDDEN_OUTSIDE_SKILLS:
                    assert forbidden not in lower, f"{md.name}: references {forbidden}"
                for retired in RETIRED_SKILLS:
                    assert retired not in text, f"{md.name}: references retired skill {retired}"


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


def _assert_documented_commands_parse(
    md: Path, parser: argparse.ArgumentParser, valid: set[str]
) -> int:
    """Assert every `git tree ...` invocation in `md` parses, returning the count checked."""
    invocations = _invocations(md)
    for argv in invocations:
        is_help_meta = (
            len(argv) == 2
            and argv[0].startswith("<")
            and argv[0].endswith(">")
            and argv[1] in {"-h", "--help"}
        )
        if is_help_meta:
            continue
        if not argv[0].startswith("-"):
            assert argv[0] in valid, f"{md.name}: unknown subcommand {argv[0]}"
        if len(argv) == 1 or argv[1:] in (["-h"], ["--help"]):
            continue
        _, unknown = parser.parse_known_args(argv)
        assert unknown == [], f"{md.name}: unrecognized {unknown} in {argv}"
    return len(invocations)


def _invocations(skill_md: Path) -> list[list[str]]:
    """Every `git tree ...` command in a skill, as argv without the `git tree` prefix.

    Only code is collected, inline spans and fenced blocks, so prose that happens to name the
    tool ("when git tree reports orphans") is not mistaken for an invocation.
    """
    text = skill_md.read_text()
    raw = [m.group(1) for m in re.finditer(r"`git tree ([^`\n]+)`", text)]
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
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
