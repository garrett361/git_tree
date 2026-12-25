from __future__ import annotations

import json
from pathlib import Path

import pytest

from git_tree._skills import _bundled_skills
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
