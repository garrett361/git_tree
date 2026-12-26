"""The `install` command: install bundled Agent Skills or the roff man page."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._registry import subcommand
from git_tree._render import _render_manpage, _set_completer
from git_tree._skills import (
    _bundled_skills,
    _is_git_tree_skill,
    _retired_skill_entries,
    _skill_dirs,
)

if TYPE_CHECKING:
    import argparse


def _place_skill(source: Path, dest: Path) -> str:
    """Symlink `source` at `dest`, replacing a previous git-tree install."""
    replaced = dest.is_symlink()
    if replaced:
        dest.unlink()
    dest.symlink_to(source, target_is_directory=True)
    return "Updated" if replaced else "Installed"


def _install_skills(dir_arg: str | None) -> None:
    """Symlink bundled skills into destinations and retire git-tree's own old links."""
    skills = _bundled_skills()
    dirs = _skill_dirs(dir_arg)

    conflicts = [
        str(dest)
        for d in dirs
        for skill in skills
        if (dest := d / skill.name).is_symlink() or dest.exists()
        if not _is_git_tree_skill(dest, skill)
    ]
    if conflicts:
        raise TreeError(
            "These paths already exist and were not installed by git-tree:\n"
            + "\n".join(f"  {c}" for c in conflicts)
            + "\n\nRemove them, or install elsewhere with --dir DIR. Nothing was written.",
            code=4,
        )

    placed: list[Path] = []
    for d in dirs:
        try:
            d.mkdir(parents=True, exist_ok=True)
            for skill in skills:
                dest = d / skill.name
                print(f"{_place_skill(skill, dest)} {skill.name} at {dest}", file=sys.stderr)
                placed.append(dest)
        except OSError as err:
            done = "\n".join(f"  {p}" for p in placed) or "  (none)"
            raise TreeError(
                f"Could not install into {d}: {err}\nInstalled before the failure:\n{done}",
                code=1,
            ) from err

    bundled = frozenset(skill.name for skill in skills)
    for d in dirs:
        owned, foreign = _retired_skill_entries(d, bundled)
        kept = list(foreign)
        for dest in owned:
            if _is_git_tree_skill(dest, dest.name):
                dest.unlink()
                print(f"Removed retired skill {dest.name} at {dest}", file=sys.stderr)
            elif dest.is_symlink() or dest.exists():
                kept.append(dest)
        for dest in kept:
            print(f"Kept {dest.name} at {dest} (not installed by git-tree)", file=sys.stderr)


def _install_manpage(parser: argparse.ArgumentParser, dir_arg: str | None) -> None:
    """Write the rendered roff man page to `git-tree.1` in the destination directory."""
    man_dir = (
        Path.home() / ".local/share/man/man1" if dir_arg is None else Path(dir_arg).expanduser()
    )
    dest = man_dir / "git-tree.1"
    if dest.is_symlink():
        raise TreeError(
            f"Cannot overwrite symlink {dest}.\n"
            "Remove it, or install elsewhere with --dir DIR. Nothing was written.",
            code=4,
        )
    roff = _render_manpage(parser)
    man_dir.mkdir(parents=True, exist_ok=True)
    dest.write_text(roff)
    print(f"Installed man page to {dest}", file=sys.stderr)


def arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "target",
        choices=["skills", "manpage"],
        help="What to install: bundled agent skills or the roff man page",
    )
    _set_completer(
        p.add_argument(
            "--dir",
            metavar="DIR",
            help="Destination directory (default: ~/.claude/skills and ~/.agents/skills for "
            "skills; ~/.local/share/man/man1 for manpage)",
        ),
        "directories",
    )


@subcommand(
    "install",
    "Install bundled agent skills or the man page",
    description="Install bundled agent skills as symlinks into ~/.claude/skills and "
    "~/.agents/skills, or write the roff man page to ~/.local/share/man/man1/git-tree.1. "
    "Under --json, returns bare {command, ok: true}.",
    arguments=arguments,
)
def cmd_install(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Install bundled agent skills or the roff man page."""
    if args.dir == "":
        raise TreeError("Option --dir must not be empty.", code=2)
    try:
        if args.target == "skills":
            _install_skills(args.dir)
        else:
            _install_manpage(parser, args.dir)
    except (OSError, RuntimeError) as err:
        raise TreeError(f"Could not install {args.target}: {err}", code=1) from err
