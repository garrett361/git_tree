from __future__ import annotations

import json
from pathlib import Path

import pytest

from git_tree._skills import RETIRED_SKILLS, _bundled_skills, _retired_skill_entries
from git_tree.cli import main

SKILL_NAMES = {
    "git-tree-land",
    "git-tree-doctor",
    "git-tree-propagate",
    "git-tree-plan",
    "git-tree-plan-impl",
    "git-tree-stack-prs",
}


def _foreign_skill(path: Path) -> None:
    """Create a skill directory at `path` that git-tree did not install."""
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text("---\nname: someone-elses\ndescription: not ours\n---\n\nhi\n")


def _bundle_single_skill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str = "git-tree"
) -> Path:
    """Stub `_bundled_skills` to expose one bundled skill at `name`."""
    source = tmp_path / "pkg" / "git_tree" / "skills" / name
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: bundled\n---\n\nhi\n")
    monkeypatch.setattr("git_tree._cmd_install._bundled_skills", lambda: [source])
    return source


def _git_tree_link(
    dest_dir: Path,
    link_name: str,
    target_root: Path,
    target_name: str | None = None,
    *,
    exists: bool,
) -> Path:
    """Create a git-tree-shaped symlink at `dest_dir / link_name`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = target_root / "git_tree" / "skills" / (target_name or link_name)
    if exists:
        target.mkdir(parents=True, exist_ok=True)
    link = dest_dir / link_name
    link.symlink_to(target, target_is_directory=True)
    return link


class TestInstallSkills:
    def test_symlinks_resolve_to_the_bundled_directories(self, capsys, tmp_path) -> None:
        main(["install", "skills", "--dir", str(tmp_path)])
        for source in _bundled_skills():
            dest = tmp_path / source.name
            assert dest.is_symlink()
            assert dest.resolve() == source.resolve()
            assert (dest / "SKILL.md").is_file()
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Installed" in captured.err

    def test_reinstall_is_idempotent(self, capsys, tmp_path) -> None:
        main(["install", "skills", "--dir", str(tmp_path)])
        capsys.readouterr()
        main(["install", "skills", "--dir", str(tmp_path)])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Updated" in captured.err
        for source in _bundled_skills():
            assert (tmp_path / source.name).resolve() == source.resolve()

    def test_install_returns_a_bare_envelope(self, capsys, tmp_path) -> None:
        main(["--json", "install", "skills", "--dir", str(tmp_path)])
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"command": "install", "ok": True}
        assert "Installed" in captured.err

    def test_installs_into_both_harness_directories_by_default(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        main(["install", "skills"])
        for parent in (tmp_path / ".claude/skills", tmp_path / ".agents/skills"):
            for source in _bundled_skills():
                assert (parent / source.name).resolve() == source.resolve()

    def test_unwritable_destination_reports_what_landed(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        (tmp_path / ".agents").write_text("not a directory")
        with pytest.raises(SystemExit) as exc:
            main(["install", "skills"])
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Installed before the failure" in err
        for name in SKILL_NAMES:
            assert str(tmp_path / ".claude/skills" / name) in err

    def test_filesystem_failure_is_an_error_envelope_not_a_traceback(
        self, capsys, tmp_path
    ) -> None:
        target = tmp_path / "afile"
        target.write_text("x")
        with pytest.raises(SystemExit) as exc:
            main(["--json", "install", "skills", "--dir", str(target)])
        assert exc.value.code == 1
        env = json.loads(capsys.readouterr().out)
        assert env["command"] == "install"
        assert env["ok"] is False
        assert env["error"]["kind"] == "error"
        assert env["error"]["code"] == 1


class TestSkillOwnership:
    @pytest.mark.parametrize("old_clone_exists", [True, False], ids=["moved", "deleted"])
    def test_link_from_a_relocated_package_is_still_ours(self, tmp_path, old_clone_exists) -> None:
        dest_dir = tmp_path / "dest"
        dest_dir.mkdir()
        for source in _bundled_skills():
            old = tmp_path / "old-clone" / "git_tree" / "skills" / source.name
            if old_clone_exists:
                old.mkdir(parents=True)
            (dest_dir / source.name).symlink_to(old, target_is_directory=True)

        main(["install", "skills", "--dir", str(dest_dir)])
        for source in _bundled_skills():
            assert (dest_dir / source.name / "SKILL.md").is_file()


class TestRefusesToClobber:
    def test_foreign_entry_is_refused(self, capsys, tmp_path) -> None:
        foreign = tmp_path / "git-tree-land"
        _foreign_skill(foreign)
        with pytest.raises(SystemExit) as exc:
            main(["install", "skills", "--dir", str(tmp_path)])
        assert exc.value.code == 4
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(foreign) in captured.err

    def test_foreign_entry_refusal_emits_precondition_json_envelope(self, capsys, tmp_path) -> None:
        foreign = tmp_path / "git-tree-land"
        _foreign_skill(foreign)
        with pytest.raises(SystemExit) as exc:
            main(["install", "skills", "--dir", str(tmp_path), "--json"])
        assert exc.value.code == 4
        env = json.loads(capsys.readouterr().out)
        assert env["command"] == "install"
        assert env["ok"] is False
        assert env["error"]["kind"] == "precondition"
        assert env["error"]["code"] == 4

    def test_symlink_pointing_outside_the_package_is_refused(self, tmp_path) -> None:
        elsewhere = tmp_path / "elsewhere"
        _foreign_skill(elsewhere)
        dest_dir = tmp_path / "dest"
        dest_dir.mkdir()
        (dest_dir / "git-tree-land").symlink_to(elsewhere, target_is_directory=True)
        with pytest.raises(SystemExit) as exc:
            main(["install", "skills", "--dir", str(dest_dir)])
        assert exc.value.code == 4
        assert (dest_dir / "git-tree-land").resolve() == elsewhere.resolve()

    def test_nothing_is_written_when_one_destination_conflicts(self, tmp_path) -> None:
        foreign = tmp_path / "git-tree-land"
        _foreign_skill(foreign)
        original = (foreign / "SKILL.md").read_text()
        with pytest.raises(SystemExit):
            main(["install", "skills", "--dir", str(tmp_path)])
        assert (foreign / "SKILL.md").read_text() == original
        assert not (tmp_path / "git-tree-doctor").exists()


class TestRetireSkills:
    def test_removes_dangling_and_live_retired_links(self, capsys, monkeypatch, tmp_path) -> None:
        bundled = _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        dangling = _git_tree_link(dest_dir, "git-tree-land", tmp_path / "gone", exists=False)
        live = _git_tree_link(dest_dir, "git-tree-doctor", tmp_path / "old", exists=True)

        main(["install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        assert captured.out == ""
        assert (dest_dir / bundled.name).resolve() == bundled.resolve()
        assert not dangling.is_symlink()
        assert not live.is_symlink()
        removed_lines = [line for line in captured.err.splitlines() if line.startswith("Removed ")]
        assert len(removed_lines) == 2
        assert any(str(dangling) in line for line in removed_lines)
        assert any(str(live) in line for line in removed_lines)

    def test_json_envelope_stays_bare_when_retiring_links(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        retired = _git_tree_link(dest_dir, "git-tree-land", tmp_path / "gone", exists=False)

        main(["--json", "install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        assert json.loads(captured.out) == {"command": "install", "ok": True}
        assert not retired.is_symlink()
        assert str(retired) in captured.err

    def test_keeps_unknown_git_tree_shaped_links_and_renamed_aliases(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        unknown = _git_tree_link(dest_dir, "git-tree-other", tmp_path / "old", exists=True)
        alias = _git_tree_link(
            dest_dir, "my-land-alias", tmp_path / "old", "git-tree-land", exists=True
        )
        unknown_target = unknown.readlink()
        alias_target = alias.readlink()

        main(["install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        assert unknown.is_symlink()
        assert unknown.readlink() == unknown_target
        assert alias.is_symlink()
        assert alias.readlink() == alias_target
        assert str(unknown) not in captured.err
        assert str(alias) not in captured.err

    def test_keeps_retired_name_link_pointing_at_different_skill_or_indirect_target(
        self, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        mismatched = _git_tree_link(
            dest_dir, "git-tree-land", tmp_path / "old", "git-tree-doctor", exists=True
        )
        real_target = tmp_path / "old" / "git_tree" / "skills" / "git-tree-plan"
        real_target.mkdir(parents=True)
        hop = tmp_path / "hop-alias"
        hop.symlink_to(real_target, target_is_directory=True)
        indirect = dest_dir / "git-tree-plan"
        indirect.symlink_to(hop, target_is_directory=True)

        mismatched_target = mismatched.readlink()
        indirect_target = indirect.readlink()

        main(["install", "skills", "--dir", str(dest_dir)])

        assert mismatched.is_symlink()
        assert mismatched.readlink() == mismatched_target
        assert indirect.is_symlink()
        assert indirect.readlink() == indirect_target

    def test_keeps_and_reports_foreign_directory_or_symlink_with_retired_name(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        foreign_dir = dest_dir / "git-tree-land"
        _foreign_skill(foreign_dir)
        original = (foreign_dir / "SKILL.md").read_text()

        elsewhere = tmp_path / "elsewhere"
        _foreign_skill(elsewhere)
        foreign_link = dest_dir / "git-tree-doctor"
        foreign_link.symlink_to(elsewhere, target_is_directory=True)

        dangling_foreign = dest_dir / "git-tree-plan"
        dangling_foreign.symlink_to(tmp_path / "missing-elsewhere", target_is_directory=True)

        main(["install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        assert captured.out == ""
        assert (foreign_dir / "SKILL.md").read_text() == original
        assert foreign_link.is_symlink()
        assert foreign_link.readlink() == elsewhere
        assert dangling_foreign.is_symlink()
        assert str(foreign_dir) in captured.err
        assert str(foreign_link) in captured.err
        assert str(dangling_foreign) in captured.err
        assert "Removed" not in captured.err

    def test_conflict_in_second_destination_leaves_both_unchanged(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        bundled = _bundle_single_skill(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        first = tmp_path / ".claude/skills"
        second = tmp_path / ".agents/skills"
        first_retired = _git_tree_link(first, "git-tree-land", tmp_path / "old", exists=False)
        second_retired = _git_tree_link(second, "git-tree-land", tmp_path / "old", exists=False)
        conflict = second / bundled.name
        _foreign_skill(conflict)
        conflict_text = (conflict / "SKILL.md").read_text()

        with pytest.raises(SystemExit) as exc:
            main(["install", "skills"])
        captured = capsys.readouterr()

        assert exc.value.code == 4
        assert first_retired.is_symlink()
        assert second_retired.is_symlink()
        assert not (first / bundled.name).is_symlink()
        assert not (first / bundled.name).exists()
        assert (conflict / "SKILL.md").read_text() == conflict_text
        assert "Removed" not in captured.err

    def test_write_failure_in_second_destination_removes_nothing_anywhere(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        first = tmp_path / ".claude/skills"
        first_retired = _git_tree_link(first, "git-tree-land", tmp_path / "old", exists=False)
        (tmp_path / ".agents").write_text("not a directory")

        with pytest.raises(SystemExit) as exc:
            main(["install", "skills"])
        captured = capsys.readouterr()

        assert exc.value.code == 1
        assert first_retired.is_symlink()
        assert "Removed" not in captured.err

    def test_dir_flag_isolates_retirement_to_that_directory(self, monkeypatch, tmp_path) -> None:
        bundled = _bundle_single_skill(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        claude_link = _git_tree_link(
            tmp_path / ".claude/skills", "git-tree-land", tmp_path / "old", exists=False
        )
        agents_link = _git_tree_link(
            tmp_path / ".agents/skills", "git-tree-land", tmp_path / "old", exists=False
        )
        custom = tmp_path / "custom"
        custom_link = _git_tree_link(custom, "git-tree-land", tmp_path / "old", exists=False)

        main(["install", "skills", "--dir", str(custom)])

        assert not custom_link.is_symlink()
        assert (custom / bundled.name).resolve() == bundled.resolve()
        assert claude_link.is_symlink()
        assert agents_link.is_symlink()
        assert not (tmp_path / ".claude/skills" / bundled.name).exists()
        assert not (tmp_path / ".agents/skills" / bundled.name).exists()

    def test_default_install_retires_links_in_both_harness_directories(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        bundled = _bundle_single_skill(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        claude_link = _git_tree_link(
            tmp_path / ".claude/skills", "git-tree-land", tmp_path / "old", exists=False
        )
        agents_link = _git_tree_link(
            tmp_path / ".agents/skills", "git-tree-land", tmp_path / "old", exists=True
        )

        main(["install", "skills"])
        captured = capsys.readouterr()

        assert not claude_link.is_symlink()
        assert not agents_link.is_symlink()
        assert (tmp_path / ".claude/skills" / bundled.name).resolve() == bundled.resolve()
        assert (tmp_path / ".agents/skills" / bundled.name).resolve() == bundled.resolve()
        removed_lines = [line for line in captured.err.splitlines() if line.startswith("Removed ")]
        assert len(removed_lines) == 2

    def test_rechecks_ownership_before_unlink_when_replaced_after_discovery(
        self, capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        dest_dir = tmp_path / "dest"
        retired = _git_tree_link(dest_dir, "git-tree-land", tmp_path / "old", exists=False)
        elsewhere = tmp_path / "elsewhere"
        _foreign_skill(elsewhere)

        def _discover_then_swap(d: Path, bundled: frozenset[str]) -> tuple[list[Path], list[Path]]:
            owned, foreign = _retired_skill_entries(d, bundled)
            retired.unlink()
            retired.symlink_to(elsewhere, target_is_directory=True)
            return owned, foreign

        monkeypatch.setattr("git_tree._cmd_install._retired_skill_entries", _discover_then_swap)

        main(["install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        assert captured.out == ""
        assert retired.is_symlink()
        assert retired.readlink() == elsewhere
        assert f"Kept {retired.name} at {retired}" in captured.err
        assert "Removed" not in captured.err

    def test_nothing_is_removed_while_names_are_still_bundled(self, capsys, tmp_path) -> None:
        assert RETIRED_SKILLS == SKILL_NAMES
        dest_dir = tmp_path / "dest"
        for name in SKILL_NAMES:
            _git_tree_link(dest_dir, name, tmp_path / "old", exists=False)

        main(["install", "skills", "--dir", str(dest_dir)])
        captured = capsys.readouterr()

        for source in _bundled_skills():
            dest = dest_dir / source.name
            assert dest.is_symlink()
            assert dest.resolve() == source.resolve()
        assert "Removed" not in captured.err
        assert "Kept" not in captured.err


class TestInstallManpage:
    def test_writes_file_and_reports_path(self, capsys, tmp_path) -> None:
        man_dir = tmp_path / "man1"
        main(["install", "manpage", "--dir", str(man_dir)])
        dest = man_dir / "git-tree.1"
        assert dest.is_file()
        assert dest.read_text().startswith(".TH GIT-TREE 1\n")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(dest) in captured.err

    def test_installs_into_default_man_dir(self, capsys, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        main(["install", "manpage"])
        dest = tmp_path / ".local/share/man/man1/git-tree.1"
        assert dest.is_file()
        assert dest.read_text().startswith(".TH GIT-TREE 1\n")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(dest) in captured.err

    def test_install_returns_a_bare_envelope(self, capsys, tmp_path) -> None:
        man_dir = tmp_path / "man1"
        main(["install", "manpage", "--dir", str(man_dir), "--json"])
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"command": "install", "ok": True}
        assert str(man_dir / "git-tree.1") in captured.err

    def test_filesystem_failure_is_an_error_envelope(self, capsys, tmp_path) -> None:
        target = tmp_path / "afile"
        target.write_text("x")
        with pytest.raises(SystemExit) as exc:
            main(["install", "manpage", "--dir", str(target), "--json"])
        assert exc.value.code == 1
        env = json.loads(capsys.readouterr().out)
        assert env["command"] == "install"
        assert env["ok"] is False
        assert env["error"]["kind"] == "error"
        assert env["error"]["code"] == 1

    def test_reinstall_overwrites_existing_regular_file(self, capsys, tmp_path) -> None:
        man_dir = tmp_path / "man1"
        man_dir.mkdir()
        dest = man_dir / "git-tree.1"
        dest.write_text("old manpage")
        main(["install", "manpage", "--dir", str(man_dir)])
        assert dest.read_text().startswith(".TH GIT-TREE 1\n")
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(dest) in captured.err

    @pytest.mark.parametrize("extra", [[], ["--json"]])
    def test_symlink_destination_is_refused_without_modifying_target(
        self, capsys, tmp_path, extra: list[str]
    ) -> None:
        outside = tmp_path / "outside.txt"
        outside.write_text("keep me")
        man_dir = tmp_path / "man1"
        man_dir.mkdir()
        dest = man_dir / "git-tree.1"
        dest.symlink_to(outside)

        with pytest.raises(SystemExit) as exc:
            main(["install", "manpage", "--dir", str(man_dir), *extra])
        assert exc.value.code == 4
        assert outside.read_text() == "keep me"
        captured = capsys.readouterr()
        assert str(dest) in captured.err
        if extra:
            env = json.loads(captured.out)
            assert env["command"] == "install"
            assert env["ok"] is False
            assert env["error"]["kind"] == "precondition"
            assert env["error"]["code"] == 4
        else:
            assert captured.out == ""


class TestInstallUsage:
    @pytest.mark.parametrize(
        "argv",
        [
            ["install"],
            ["install", "bogus"],
            ["install", "--json"],
            ["install", "bogus", "--json"],
        ],
    )
    def test_missing_or_unknown_target_exits_2(self, argv: list[str], capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        if "--json" in argv:
            env = json.loads(captured.out)
            assert env["command"] == "install"
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""

    @pytest.mark.parametrize(
        ("target", "extra"),
        [
            ("skills", []),
            ("skills", ["--json"]),
            ("manpage", []),
            ("manpage", ["--json"]),
        ],
    )
    def test_empty_dir_exits_2_without_writing_to_default_dirs(
        self, target: str, extra: list[str], capsys, monkeypatch, tmp_path
    ) -> None:
        _bundle_single_skill(monkeypatch, tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        claude_retired = _git_tree_link(
            tmp_path / ".claude/skills", "git-tree-land", tmp_path / "old", exists=False
        )

        with pytest.raises(SystemExit) as exc:
            main(["install", target, "--dir", "", *extra])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        if extra:
            env = json.loads(captured.out)
            assert env["command"] == "install"
            assert env["ok"] is False
            assert env["error"]["kind"] == "usage"
            assert env["error"]["code"] == 2
        else:
            assert captured.out == ""
            assert "--dir" in captured.err
        assert claude_retired.is_symlink()
        assert not (tmp_path / ".claude/skills/git-tree").exists()
        assert not (tmp_path / ".agents/skills").exists()
        assert not (tmp_path / ".local/share/man/man1/git-tree.1").exists()
