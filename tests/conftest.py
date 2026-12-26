from __future__ import annotations

import argparse
import functools
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

FZF_SELECT = "git_tree._prompt.fzf_select"
"""Monkeypatch target for the fzf picker, named once so tests don't each hard-code the module
a production function happens to live in."""


@functools.cache
def _cli_arg_defaults() -> dict[str, object]:
    from git_tree.cli import _build_parser

    parser = _build_parser()
    actions = list(parser._actions)
    sub = next((a for a in actions if isinstance(a, argparse._SubParsersAction)), None)
    if sub is not None:
        for subparser in sub.choices.values():
            actions.extend(subparser._actions)
    defaults: dict[str, object] = {}
    for action in actions:
        if action.dest == "help" or action.default is argparse.SUPPRESS:
            continue
        # Several dests are shared across subcommands (`branch`, `--yes`, `--force`, ...). Taking
        # the first would silently depend on subcommand listing order, so require agreement
        # instead: this namespace has one value per dest and cannot represent a disagreement.
        if action.dest in defaults and defaults[action.dest] != action.default:
            raise AssertionError(
                f"`{action.dest}` has conflicting defaults across subcommands "
                f"({defaults[action.dest]!r} vs {action.default!r}); cli_args cannot represent "
                "both. Give the flag one default, or build that subcommand's namespace by hand."
            )
        defaults.setdefault(action.dest, action.default)
    return defaults


def cli_args(**overrides: object) -> argparse.Namespace:
    """A complete git-tree args namespace, every flag at its parser default, for calling `cmd_*`
    handlers directly. Built by walking the real parser, so it stays in sync with the command
    surface and production code never needs `getattr` fallbacks to tolerate partial fixtures."""
    values = {**_cli_arg_defaults(), **overrides}
    if values.get("json"):
        values["no_input"] = True
    return argparse.Namespace(**values)


def _git(*args: str, cwd: Path, check: bool = True, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )
    return result.stdout.strip()


@dataclass
class RepoHelper:
    work: Path
    origin: Path

    def git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        return _git(*args, cwd=cwd or self.work, check=check)

    def commit(
        self, filename: str = "f.txt", content: str | None = None, message: str | None = None
    ) -> None:
        if content is None:
            content = filename
        (self.work / filename).parent.mkdir(parents=True, exist_ok=True)
        (self.work / filename).write_text(content)
        self.git("add", filename)
        self.git("commit", "-m", message or f"add {filename}")

    def branch(self, name: str, parent: str | None = None) -> None:
        self.git("branch", name)
        if parent:
            self.set_parent(name, parent)

    def checkout(self, name: str) -> None:
        self.git("checkout", name)

    def set_parent(self, branch: str, parent: str) -> None:
        self.git("config", f"branch.{branch}.tree-parent-branch", parent)
        fork = self.git("merge-base", parent, branch)
        self.git("config", f"branch.{branch}.tree-fork-commit", fork)

    def worktree(self, branch: str, path: str | None = None) -> Path:
        wt_path = self.work.parent / (path or f"wt-{branch}")
        self.git("worktree", "add", str(wt_path), branch)
        return wt_path

    def dirty(
        self, filename: str = "dirty.txt", content: str = "dirty", cwd: Path | None = None
    ) -> None:
        target = cwd or self.work
        (target / filename).write_text(content)

    @property
    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def log_oneline(self, ref: str = "HEAD") -> list[str]:
        out = self.git("log", "--oneline", ref)
        return out.splitlines() if out else []

    def push(self, branch: str) -> None:
        self.git("push", "-u", "origin", branch)

    def enable_rerere(self) -> None:
        self.git("config", "rerere.enabled", "true")
        self.git("config", "core.editor", "true")

    def rebase_interactive(self, worktree: Path, onto: str, verb: str) -> None:
        """Hand-run `git rebase -i <onto>` in `worktree`, rewriting the first `pick` to `verb`.

        The sequence editor is a Python snippet rather than `sed -i`, whose in-place flag differs
        between BSD and GNU. Stops at that step, which is how a user reaches an in-progress amend.
        """
        rewrite = (
            "import pathlib,sys;p=pathlib.Path(sys.argv[1]);"
            f"p.write_text(p.read_text().replace('pick', {verb!r}, 1))"
        )
        env = {
            **os.environ,
            "GIT_SEQUENCE_EDITOR": f"{shlex.quote(sys.executable)} -c {shlex.quote(rewrite)}",
            "GIT_EDITOR": "true",
        }
        _git("rebase", "-i", onto, cwd=worktree, check=False, env=env)

    def stop_rebase_clean(self, worktree: Path, onto: str, filename: str) -> None:
        """Leave `worktree` mid-rebase onto `onto` with a clean `git status`.

        Rebase until `filename` conflicts, then resolve it to the base's own version and stage
        it, so the index matches HEAD and `git status --porcelain` is empty while `rebase-merge/`
        survives with a correct `onto`. Interactive `break`/`edit` stops would be the other way
        to reach this state, but they need a sequence editor and set `amend`/non-`pick` markers.
        """
        from git_tree._worktree import _active_rebase_onto, _has_active_rebase

        self.git("-c", "core.editor=true", "rebase", onto, cwd=worktree, check=False)
        self.git("checkout", "--ours", "--", filename, cwd=worktree)
        self.git("add", filename, cwd=worktree)
        # Assert both halves of the promise, not just the clean one. Callers gate
        # destructive-command tests on this state, so a rebase that finished, or stopped onto
        # something else, would quietly turn those into tests of nothing.
        assert _has_active_rebase(worktree), "expected a stopped rebase, not a finished one"
        assert _active_rebase_onto(worktree) == self.git("rev-parse", onto), (
            f"expected the rebase to be stopped onto {onto}"
        )
        assert not self.git("status", "--porcelain", cwd=worktree), "expected a clean stop"


def stopped_rebase(repo: RepoHelper, tmp_path: Path, branch: str = "A") -> Path:
    """Fork `branch` off main, give each side a conflicting edit to shared.txt, and leave
    `branch`'s worktree mid-rebase onto main with a clean status. Returns that worktree."""
    repo.commit("shared.txt", "base", "base shared")
    repo.branch(branch, parent="main")
    wt = repo.worktree(branch, str(tmp_path / f"wt-{branch}"))
    (wt / "shared.txt").write_text(f"{branch} version")
    repo.git("add", "shared.txt", cwd=wt)
    repo.git("commit", "-m", f"{branch} edits shared", cwd=wt)
    repo.checkout("main")
    repo.commit("shared.txt", "main version", "main edits shared")
    repo.stop_rebase_clean(wt, "main", "shared.txt")
    return wt


def add_submodule(repo: RepoHelper, name: str, tmp_path: Path) -> Path:
    """Create a sub-repo and add it to `repo` as a submodule. Returns its path in the worktree."""
    sub_repo = tmp_path / f"sub-{name}"
    sub_repo.mkdir()
    _git("init", cwd=sub_repo)
    _git("config", "user.email", "test@test.com", cwd=sub_repo)
    _git("config", "user.name", "Test", cwd=sub_repo)
    (sub_repo / "readme.txt").write_text("sub content")
    _git("add", "readme.txt", cwd=sub_repo)
    _git("commit", "-m", "sub init", cwd=sub_repo)
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", str(sub_repo), name)
    repo.git("commit", "-m", f"add submodule {name}")
    return repo.work / name


def corrupt_submodule(worktree: Path, submodule_path: str) -> None:
    """Point a submodule's `.git` pointer at nothing, so its health check fails."""
    dot_git = worktree / submodule_path / ".git"
    dot_git.write_text("gitdir: /nonexistent/path/that/does/not/exist\n")


def allow_file_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let submodule clones over file:// through, for the code under test.

    `-c protocol.file.allow=always` covers only the test's own git calls; production code spawns
    its own git, so the setting has to reach those through the environment.
    """
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")


def _git_local_env_vars() -> tuple[str, ...]:
    """Return every repository-locating environment variable git honors."""
    clean_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    result = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        check=True,
        env=clean_env,
    )
    return tuple(line for line in result.stdout.splitlines() if line)


def pytest_configure() -> None:
    """Scrub inherited repository-locating git variables from the test process environment."""
    for var in _git_local_env_vars():
        os.environ.pop(var, None)


@pytest.fixture(scope="session")
def _git_global_config(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A controlled global git config so tests never inherit the developer's ~/.gitconfig,
    keeping results deterministic across machines. rerere is off here; a test that needs to
    record a rerere resolution with its own git commands turns it on per-repo via
    RepoHelper.enable_rerere (repo config overrides this file)."""
    template_dir = tmp_path_factory.mktemp("git-template")
    (template_dir / "hooks").mkdir()
    cfg = tmp_path_factory.mktemp("gitconfig") / "config"
    cfg.write_text(
        f"[init]\n\tdefaultBranch = main\n\ttemplateDir = {template_dir}\n"
        "[user]\n\tname = Test\n\temail = test@test.com\n"
        "[rerere]\n\tenabled = false\n"
        "[commit]\n\tgpgsign = false\n"
        "[tag]\n\tgpgsign = false\n"
        "[core]\n\tautocrlf = false\n\teditor = true\n"
    )
    return cfg


_EDITOR_ENV_VARS = ("GIT_EDITOR", "VISUAL", "EDITOR", "GIT_SEQUENCE_EDITOR")


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch: pytest.MonkeyPatch, _git_global_config: Path) -> None:
    """Isolate every test's git config, editor variables, and prompts from the host environment."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_git_global_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    for var in _EDITOR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def _copy_repo_template(template: Path, dest: Path) -> RepoHelper:
    """Copy a template repo pair into `dest` and repoint its origin URL."""
    origin = dest / "origin.git"
    work = dest / "work"
    shutil.copytree(template / "origin.git", origin)
    shutil.copytree(template / "work", work)
    config_path = work / ".git" / "config"
    old_url = f"\turl = {template / 'origin.git'}\n"
    config_text = config_path.read_text()
    assert old_url in config_text
    config_path.write_text(config_text.replace(old_url, f"\turl = {origin}\n", 1))
    return RepoHelper(work=work, origin=origin)


@pytest.fixture(scope="session")
def _git_template_env(_git_global_config: Path) -> dict[str, str]:
    """Build the isolated git environment shared by session repo templates."""
    return {
        **{k: v for k, v in os.environ.items() if k not in _EDITOR_ENV_VARS},
        "GIT_CONFIG_GLOBAL": str(_git_global_config),
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


@pytest.fixture(scope="session")
def _repo_template(
    tmp_path_factory: pytest.TempPathFactory, _git_template_env: dict[str, str]
) -> Path:
    """Build the bare-origin + clone + initial-pushed-commit skeleton ONCE per session. Each
    `repo` copies this instead of re-running init/clone/commit/push (~7x cheaper per test).
    Built with the isolated global config baked into the environment so the session fixture
    doesn't depend on the function-scoped monkeypatch that `repo` uses."""
    root = tmp_path_factory.mktemp("repo-template")

    origin = root / "origin.git"
    origin.mkdir()
    _git("init", "--bare", cwd=origin, env=_git_template_env)

    work = root / "work"
    _git("clone", str(origin), str(work), cwd=root, env=_git_template_env)
    _git("config", "user.email", "test@test.com", cwd=work, env=_git_template_env)
    _git("config", "user.name", "Test", cwd=work, env=_git_template_env)
    (work / "init.txt").write_text("init")
    _git("add", "init.txt", cwd=work, env=_git_template_env)
    _git("commit", "-m", "initial commit", cwd=work, env=_git_template_env)
    _git("push", "-u", "origin", "main", cwd=work, env=_git_template_env)

    return root


@pytest.fixture
def repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_git_config: None,
    _repo_template: Path,
) -> RepoHelper:
    helper = _copy_repo_template(_repo_template, tmp_path)
    monkeypatch.chdir(helper.work)
    return helper


@pytest.fixture(scope="session")
def _submodule_repo_template(
    tmp_path_factory: pytest.TempPathFactory,
    _git_template_env: dict[str, str],
    _repo_template: Path,
) -> Path:
    """Build a repo skeleton with a `mysub` submodule committed on main once per worker."""
    root = tmp_path_factory.mktemp("submodule-repo-template")
    work = _copy_repo_template(_repo_template, root).work

    sub_repo = root / "sub-mysub"
    sub_repo.mkdir()
    _git("init", cwd=sub_repo, env=_git_template_env)
    (sub_repo / "readme.txt").write_text("sub content")
    _git("add", "readme.txt", cwd=sub_repo, env=_git_template_env)
    _git("commit", "-m", "sub init", cwd=sub_repo, env=_git_template_env)

    _git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(sub_repo),
        "mysub",
        cwd=work,
        env=_git_template_env,
    )
    _git("commit", "-m", "add submodule mysub", cwd=work, env=_git_template_env)

    return root


@pytest.fixture
def repo_with_submodule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _isolate_git_config: None,
    _submodule_repo_template: Path,
) -> RepoHelper:
    """Copy the pre-built submodule repo, repoint origin, and allow file:// submodule clones."""
    helper = _copy_repo_template(_submodule_repo_template, tmp_path)
    allow_file_protocol(monkeypatch)
    monkeypatch.chdir(helper.work)
    return helper


@pytest.fixture
def no_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if stdin is read for confirmation or prompting."""

    def _refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("interactive prompt should not be consulted")

    monkeypatch.setattr("builtins.input", _refuse)


@pytest.fixture
def no_fzf(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the fzf picker is consulted at all."""

    def _refuse(*_args: object, **_kwargs: object) -> list[str]:
        raise AssertionError("fzf picker should not be consulted")

    monkeypatch.setattr(FZF_SELECT, _refuse)


@pytest.fixture
def pick_fzf(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Stub the fzf picker to return `chosen`; call with no arguments for a cancelled pick."""

    def _pick(*chosen: str) -> None:
        monkeypatch.setattr(FZF_SELECT, lambda items, **kw: list(chosen))

    return _pick
