"""Bundled Agent Skills discovery and symlink ownership checks."""

from __future__ import annotations

from pathlib import Path

from git_tree._errors import TreeError

_SKILL_INSTALL_DIRS = (".claude/skills", ".agents/skills")


def _skill_dirs(dir_arg: str | None) -> list[Path]:
    """Return the target directories for listing or installing bundled skills."""
    if dir_arg:
        return [Path(dir_arg).expanduser()]
    return [Path.home() / d for d in _SKILL_INSTALL_DIRS]


def _bundled_skills() -> list[Path]:
    """Return bundled skill directories in `<name>/SKILL.md` layout."""
    root = Path(__file__).parent / "skills"
    if not root.is_dir():
        raise TreeError(f"No bundled skills found at {root}.", code=1)
    return sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file())


def _is_git_tree_skill(dest: Path, source: Path) -> bool:
    """Return whether `dest` is a symlink git-tree installed for `source`."""
    try:
        if not dest.is_symlink():
            return False
        target = dest.readlink()
    except OSError:
        return False
    return target.parts[-3:] == ("git_tree", "skills", source.name)
