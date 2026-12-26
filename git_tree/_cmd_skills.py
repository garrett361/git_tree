"""The `skills` command: list bundled Agent Skills and their install state."""

from __future__ import annotations

from typing import TYPE_CHECKING

from git_tree._errors import TreeError
from git_tree._registry import subcommand
from git_tree._render import _set_completer
from git_tree._skills import _bundled_skills, _is_git_tree_skill, _skill_dirs

if TYPE_CHECKING:
    import argparse


def arguments(p: argparse.ArgumentParser) -> None:
    _set_completer(
        p.add_argument(
            "--dir",
            metavar="DIR",
            help="Use DIR instead of the per-harness directories",
        ),
        "directories",
    )


@subcommand(
    "skills",
    "List bundled agent skills and their install state",
    description="List bundled agent skills and their install state. Under --json, returns "
    "{skills, destinations: [{skill, path, state}]} (state: installed, not_installed, or "
    "occupied).",
    arguments=arguments,
)
def cmd_skills(args: argparse.Namespace) -> dict:
    """List bundled agent skills and their install state."""
    try:
        return _list_skills(args)
    except (OSError, RuntimeError) as err:
        raise TreeError(f"Could not read the skill directories: {err}", code=1) from err


def _list_skills(args: argparse.Namespace) -> dict:
    skills = _bundled_skills()
    dirs = _skill_dirs(args.dir)
    destinations = []
    for d in dirs:
        for skill in skills:
            dest = d / skill.name
            if _is_git_tree_skill(dest, skill):
                state = "installed"
            elif dest.is_symlink() or dest.exists():
                state = "occupied"
            else:
                state = "not_installed"
            destinations.append({"skill": skill.name, "path": str(dest), "state": state})
    if not args.json:
        print("Bundled skills:")
        for skill in skills:
            print(f"  {skill.name}  ({skill})")
        print("\nDestinations:")
        for entry in destinations:
            print(f"  {entry['path']}  [{entry['state']}]")
        if any(entry["state"] == "not_installed" for entry in destinations):
            print("\nInstall with: git tree install skills")
    return {"skills": [s.name for s in skills], "destinations": destinations}
