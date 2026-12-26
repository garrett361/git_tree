"""git-tree: Cascading rebase tool for branch dependency chains."""

from __future__ import annotations

import argparse
import io
import json
import shlex
import subprocess
import sys
from importlib import metadata
from typing import Any, NoReturn

from git_tree._cmd_tree import cmd_tree
from git_tree._errors import ConflictError, ErrorKind, TreeError
from git_tree._git import _set_color_disabled
from git_tree._registry import COMMANDS
from git_tree._render import _render_completions, _render_manpage


def _version() -> str:
    try:
        return metadata.version("git-tree")
    except metadata.PackageNotFoundError:
        return "0+unknown"


def cmd_completions(args: argparse.Namespace) -> None:
    print(_render_completions(_build_parser(), args.shell))


def cmd_manpage(parser: argparse.ArgumentParser) -> None:
    sys.stdout.write(_render_manpage(parser))


_NON_JSON_COMMANDS = frozenset({"log", "manpage", "completions"})

_EPILOG = """\
tree state (git config, no external files):
  branch.<name>.tree-parent-branch   branch it stacks on
  branch.<name>.tree-fork-commit     commit where it forks from that parent
  branch.<root>.remote               single remote for the tree (on the root)

exit codes (default error.kind; `log` exits with git's own code, or 5 off-tree):
  0  ok
  1  error              unexpected git or OS failure
  2  usage              invalid arguments or unsupported flag combination
  3  conflict           resumable rebase conflict
  4  precondition       state or safety gate refusal
  5  not_a_tree_branch  target is not a tree branch this command can act on

JSON contract (--json, accepted before or after any JSON-capable subcommand):
  Emits one JSON object on stdout and routes diagnostics to stderr; implies
  --no-input, disables color, and never auto-confirms (re-run with -y).
  Argument-parsing usage errors also emit the JSON error envelope (kind usage,
  code 2) on stdout alongside stderr text when --json appears in argv.
  `-h`/`--help` and `--version` always emit plain text, even with --json.
  Success: {command, ok: true, ...}  (command is "tree" with no subcommand).
    One schema per command: state changes values, never key presence, and
    --dry-run returns the same shape as the real run.
    tree:      {current, roots, cycles, branches: [{name, parent, children,
                root, remote, fork_commit, worktree, dirty, staged, modified,
                untracked, conflicted, rebase_in_progress, ahead, behind,
                pending_from_parent, stale_fork, orphaned_parent, cyclic}]}
                current is the checked-out branch or null. fork_commit is the
                effective replay boundary (stored tree-fork-commit when valid
                and an ancestor of the branch, else merge-base(parent, branch),
                or null when there is no parent or no common history).
    skills:    {skills, destinations: [{skill, path, state}]}
                state is installed, not_installed, or occupied.
    propagate, continue, rebase, remove:
               {branches}  (affected branches, parents first)
    push:      {branches, skipped: [{branch, reason}]}
                branches are those pushed (parents first); reason is stale or
                ancestor_not_pushed.
    attach, branch, detach, install, rebuild, split:
               bare {command, ok: true}
  Error: {command, ok: false, error: {kind, code, message, branches?, remedy?}}
         Conflicts add error.branch, error.worktree, error.conflicted_files
         and set error.branches. Git-tree adds `error: ` once to its own
         message on stderr. JSON error.message omits the prefix. Git's stderr
         is reprinted as is. Argument errors keep argparse's wording.
  error.remedy is an argv array, omitted for --dry-run and all but these cases:
    A git-tree conflict (exit 3) or propagate blocked by one owned rebase:
    resolve and stage, then resume with continue, preserving
    --no-descendants and --no-auto-rerere.
    One stale fork: rebase --fork with the same scope and rerere settings
    (-y only if supplied), or attach <parent> <branch> --fork for a descendant.
    Missing root remote on push with exactly one remote: set it via git config.
  Specific error.kind values (beyond the exit-code defaults above):
    input_required         interactive value required under --no-input/--json
    confirmation_required  command needs confirmation; re-run with -y/--yes
    lease_rejected         remote ref moved under --force-with-lease
    unresolved_conflicts   unmerged files remain before continuing
    stale_fork             replay range opens with copies of parent commits
  Compatibility: ignore unknown fields; default-arm unknown error.kind values.
"""


_KIND_BY_CODE = {
    2: ErrorKind.USAGE,
    3: ErrorKind.CONFLICT,
    4: ErrorKind.PRECONDITION,
    5: ErrorKind.NOT_A_TREE_BRANCH,
}


def _envelope(args: argparse.Namespace, data: dict | None = None) -> dict:
    env = {"command": args.command or "tree", "ok": True}
    if data:
        env.update(data)  # flat merge: e.g. cmd_tree's forest keys become siblings
    return env


def _error_envelope(args: argparse.Namespace, err: TreeError) -> dict:
    env = _envelope(args)
    env["ok"] = False
    error: dict = {
        "kind": err.kind or _KIND_BY_CODE.get(err.code, ErrorKind.ERROR),
        "code": err.code,
        "message": err.message,
    }
    if err.branches:
        error["branches"] = err.branches
    if isinstance(err, ConflictError):
        error["branch"] = err.branch
        error["worktree"] = str(err.worktree)
        error["conflicted_files"] = err.conflicted_files
    if err.remedy:
        error["remedy"] = err.remedy
    env["error"] = error
    return env


def _render_error(args: argparse.Namespace, err: TreeError) -> NoReturn:
    print(f"error: {err.message}", file=sys.stderr)
    if args.json:
        print(json.dumps(_error_envelope(args, err), indent=2))
    raise SystemExit(err.code)


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, json_command: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._json_command = json_command

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        if self._json_command is not None:
            err = TreeError(message, code=2, kind=ErrorKind.USAGE)
            env = _error_envelope(argparse.Namespace(command=self._json_command), err)
            print(json.dumps(env, indent=2))
        raise SystemExit(2)


def _infer_command(raw_argv: list[str]) -> str:
    known = {*(spec.name for spec in COMMANDS), "completions", "manpage"}
    for token in raw_argv:
        if token == "--":
            break
        if not token.startswith("-"):
            return token if token in known else "tree"
    return "tree"


def _build_parser(*, json_command: str | None = None) -> argparse.ArgumentParser:
    """Build the full argument parser. Sole source of truth for the command surface: `main`
    dispatches on it (via each subparser's set_defaults(func=...)), and `_render_manpage`, `-h`,
    and `_render_completions` (both shells) all derive from it. Subcommands come from `COMMANDS`,
    which each handler populates via its own `@subcommand` decorator, so adding one means writing
    that decorator and importing the module in `git_tree/__init__.py`; a value arg that should
    complete branches or paths is tagged via `_set_completer(..., "git_heads")` (or
    `"directories"`)."""
    parser = _Parser(
        prog="git-tree",
        description=__doc__,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        json_command=json_command,
    )
    json_help = "Agent mode: emit one machine-readable JSON object on stdout (implies --no-input)"
    no_input_help = "Never prompt; error (exit 4) if a value would be asked for interactively"
    parser.add_argument(
        "--all",
        action="store_true",
        help="With no subcommand, show all trees instead of just the current one",
    )
    parser.add_argument("--json", action="store_true", help=json_help)
    parser.add_argument("--no-input", action="store_true", help=no_input_help)
    parser.add_argument("--version", action="version", version=f"git-tree {_version()}")
    # Handler dispatch lives on the parser: the no-subcommand default is cmd_tree, and each
    # dispatchable subparser overrides it via set_defaults(func=...) below. main() calls args.func.
    parser.set_defaults(func=cmd_tree)
    # --no-input and --json are accepted both before a JSON-capable subcommand (top-level, above)
    # and after it (via this shared parent). SUPPRESS on the parent copy means an absent flag
    # leaves the top-level value intact instead of clobbering it with the subparser's default.
    common = _Parser(add_help=False)
    common.add_argument(
        "--no-input", action="store_true", default=argparse.SUPPRESS, help=no_input_help
    )
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=json_help)
    sub = parser.add_subparsers(dest="command")

    for spec in COMMANDS:
        parents = [] if spec.name in _NON_JSON_COMMANDS else [common]
        p = sub.add_parser(
            spec.name,
            help=spec.help,
            description=spec.description or spec.help,
            parents=parents,
            allow_abbrev=False,
            json_command=json_command,
        )
        p.set_defaults(func=spec.handler)
        if spec.arguments is not None:
            spec.arguments(p)

    # These two set no func: main() dispatches them by name before the args.func path, because
    # they write non-envelope output to the real stdout and cmd_manpage needs the parser itself.
    completions_p = sub.add_parser(
        "completions",
        help="Emit shell completion script",
        description="Emit a shell completion script for zsh or bash to stdout.",
        allow_abbrev=False,
        json_command=json_command,
    )
    completions_p.add_argument("shell", choices=["zsh", "bash"], help="Shell type")

    sub.add_parser(
        "manpage",
        help="Emit a roff man page to stdout",
        description="Emit a roff man page to stdout.",
        allow_abbrev=False,
        json_command=json_command,
    )
    return parser


def main(argv: list[str] | None = None) -> None:  # explicit argv for tests
    if argv is None:
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(encoding=sys.getfilesystemencoding(), errors="surrogateescape")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_command = _infer_command(raw_argv) if "--json" in raw_argv else None
    parser = _build_parser(json_command=json_command)
    args, unknown = parser.parse_known_args(raw_argv)
    if unknown and args.command != "log":
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    if args.command == "log":
        before_sep = unknown[: unknown.index("--")] if "--" in unknown else unknown
        if "--json" in before_sep:
            args.json = True
        args.extra = unknown

    agent = args.json
    if agent:
        args.no_input = True
    _set_color_disabled(agent)
    try:
        if args.all and args.command is not None:
            raise TreeError("Option --all is only valid with no subcommand.", code=2)
        if args.command in _NON_JSON_COMMANDS and agent:
            hint = "; query state with `git tree --json`" if args.command == "log" else ""
            raise TreeError(f"Command '{args.command}' has no JSON form{hint}.", code=2)
        if args.command in _NON_JSON_COMMANDS and args.no_input:
            raise TreeError(f"Command '{args.command}' does not accept --no-input.", code=2)
        if args.command == "manpage":
            cmd_manpage(parser)
        elif args.command == "completions":
            cmd_completions(args)
        else:
            data = args.func(args, parser) if args.command == "install" else args.func(args)
            if agent:
                print(json.dumps(_envelope(args, data), indent=2))
    except subprocess.CalledProcessError as e:
        cmd = shlex.join(e.cmd) if isinstance(e.cmd, (list, tuple)) else str(e.cmd)
        stderr = (e.stderr or "").removesuffix("\n")
        _render_error(
            args,
            TreeError(
                f"Git command failed (exit {e.returncode}): {cmd}"
                + (f"\n{stderr}" if stderr else "")
            ),
        )
    except OSError as e:
        _render_error(args, TreeError(f"System call failed: {e}"))
    except TreeError as e:
        _render_error(args, e)
    finally:
        _set_color_disabled(False)


if __name__ == "__main__":
    main()
