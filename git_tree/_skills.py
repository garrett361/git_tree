"""Bundled Agent Skills discovery and symlink ownership checks."""

from __future__ import annotations

from pathlib import Path

from git_tree._errors import TreeError

_SKILL_INSTALL_DIRS = (".claude/skills", ".agents/skills")

RETIRED_SKILLS = frozenset(
    {
        "git-tree-doctor",
        "git-tree-land",
        "git-tree-plan",
        "git-tree-plan-impl",
        "git-tree-propagate",
        "git-tree-stack-prs",
    }
)


def _skill_dirs(dir_arg: str | None) -> list[Path]:
    """Return the target directories for listing or installing bundled skills."""
    if dir_arg is None:
        return [Path.home() / d for d in _SKILL_INSTALL_DIRS]
    if not dir_arg:
        raise TreeError("Option --dir must not be empty.", code=2)
    return [Path(dir_arg).expanduser()]


def _bundled_skills() -> list[Path]:
    """Return bundled skill directories in `<name>/SKILL.md` layout."""
    root = Path(__file__).parent / "skills"
    if not root.is_dir():
        raise TreeError(f"No bundled skills found at {root}.", code=1)
    return sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file())


def _is_git_tree_skill(dest: Path, source: Path | str) -> bool:
    """Return whether `dest` is a symlink git-tree installed for `source`."""
    name = source.name if isinstance(source, Path) else source
    try:
        if not dest.is_symlink():
            return False
        target = dest.readlink()
    except OSError:
        return False
    return target.parts[-3:] == ("git_tree", "skills", name)


def _retired_skill_entries(
    dest_dir: Path, bundled: frozenset[str]
) -> tuple[list[Path], list[Path]]:
    """Split retired, unbundled entries in `dest_dir` into git-tree links and foreign paths."""
    owned: list[Path] = []
    foreign: list[Path] = []
    if not dest_dir.is_dir():
        return owned, foreign
    for name in sorted(RETIRED_SKILLS - bundled):
        dest = dest_dir / name
        if _is_git_tree_skill(dest, name):
            owned.append(dest)
        elif dest.is_symlink() or dest.exists():
            foreign.append(dest)
    return owned, foreign
