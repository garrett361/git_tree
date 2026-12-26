from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from .conftest import _git

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_TEST = "tests/test_graph.py::TestDiscover::test_reads_tree_parent_config"


def _make_sentinel_repo(path: Path) -> Path:
    """Create a throwaway non-bare repository with one commit for isolation checks."""
    path.mkdir()
    _git("init", cwd=path)
    (path / "sentinel.txt").write_text("sentinel\n")
    _git("add", "sentinel.txt", cwd=path)
    _git("commit", "-m", "sentinel commit", cwd=path)
    return path


def _snapshot_sentinel(git_dir: Path) -> dict[str, bytes]:
    """Capture raw bytes of config, HEAD, index, and all refs in a sentinel repository."""
    snapshot: dict[str, bytes] = {
        "config": (git_dir / "config").read_bytes(),
        "HEAD": (git_dir / "HEAD").read_bytes(),
        "index": (git_dir / "index").read_bytes(),
    }
    packed_refs = git_dir / "packed-refs"
    if packed_refs.is_file():
        snapshot["packed-refs"] = packed_refs.read_bytes()
    for ref_file in sorted((git_dir / "refs").rglob("*")):
        if ref_file.is_file():
            snapshot[ref_file.relative_to(git_dir).as_posix()] = ref_file.read_bytes()
    return snapshot


@pytest.mark.parametrize("mode", ["git_dir", "work_tree_and_index"])
def test_inherited_git_env_vars_do_not_touch_sentinel_repo(tmp_path: Path, mode: str) -> None:
    """Verify fixture-using tests pass without modifying a repository named in git env vars."""
    sentinel = _make_sentinel_repo(tmp_path / "sentinel")
    git_dir = sentinel / ".git"
    before = _snapshot_sentinel(git_dir)

    env = dict(os.environ)
    if mode == "git_dir":
        env["GIT_DIR"] = str(git_dir)
    else:
        env["GIT_WORK_TREE"] = str(sentinel)
        env["GIT_INDEX_FILE"] = str(git_dir / "index")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / 'pytest-tmp'}",
            SAMPLE_TEST,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    after = _snapshot_sentinel(git_dir)
    assert after == before
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
