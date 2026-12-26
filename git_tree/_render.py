"""Shell-completion and man-page generation for the git-tree CLI."""

from __future__ import annotations

import argparse
import os

_ZSH_TEMPLATE = """\
#compdef git-tree

_git-tree() {
    local -a subcmds
    subcmds=(
__SUBCMDS__
    )

    if (( CURRENT == 2 )); then
        _describe 'subcommand' subcmds
        return
    fi

    case $words[2] in
__ARMS__
    esac
}

_git-tree "$@"
"""

_BASH_TEMPLATE = """\
_git_tree() {
    local cur prev subcmds
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    subcmds="__SUBCMDS__"

    if [[ $COMP_CWORD -eq 1 ]]; then
        COMPREPLY=($(compgen -W "$subcmds" -- "$cur"))
        return
    fi

    case "${COMP_WORDS[1]}" in
__ARMS__
    esac
}

complete -F _git_tree git-tree
"""

_COMPLETION_SKIPPED_OPTS = {"-h", "--help", "--json", "--no-input"}
_ZSH_COMPLETER_FUNCS = {"git_heads": "__git_heads", "directories": "_directories"}
_MANPAGE_COLUMNS = "80"


def _completable_actions(subparser: argparse.ArgumentParser):
    """A subparser's (options, positionals), minus -h and shared --json/--no-input."""
    options, positionals = [], []
    for action in subparser._actions:
        if any(opt in _COMPLETION_SKIPPED_OPTS for opt in action.option_strings):
            continue
        (options if action.option_strings else positionals).append(action)
    return options, positionals


def _arg_label(action: argparse.Action) -> str:
    """Return the zsh `:message:` label for an argument, preferring a string metavar over dest."""
    return action.metavar if isinstance(action.metavar, str) else action.dest


def _zsh_escape(text: str) -> str:
    """Escape a single-quoted zsh body; only `'` needs it (`'\\''` closes, escapes, reopens)."""
    return text.replace("'", "'\\''")


def _zsh_value(action: argparse.Action) -> str:
    """The zsh action after an arg's `:message:`: a completer, a literal choice set, or empty."""
    completer = getattr(action, "completer", None)
    if completer:
        return _ZSH_COMPLETER_FUNCS[completer]
    if action.choices:
        return "(" + " ".join(action.choices) + ")"
    return ""


def _zsh_spec(action: argparse.Action) -> str:
    """One zsh `_arguments` spec for an option (flag or value-taking) or a positional."""
    desc = _zsh_escape(action.help or "")
    is_positional = not action.option_strings
    if is_positional:
        return "':" + _arg_label(action) + ":" + _zsh_value(action) + "'"
    opts = action.option_strings
    is_flag = action.nargs == 0
    if is_flag:
        if len(opts) > 1:
            exclusion_group = "(" + " ".join(opts) + ")"
            return "'" + exclusion_group + "'{" + ",".join(opts) + "}'[" + desc + "]'"
        return "'" + opts[0] + "[" + desc + "]'"
    return "'" + opts[0] + "[" + desc + "]:" + _arg_label(action) + ":" + _zsh_value(action) + "'"


def _render_zsh(parser: argparse.ArgumentParser) -> str:
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    helps = {a.dest: a.help or "" for a in getattr(sub, "_choices_actions", [])}
    subcmds = "\n".join(
        f"        '{name}:{_zsh_escape(helps.get(name, ''))}'" for name in sub.choices
    )

    arms = []
    for name, subparser in sub.choices.items():
        options, positionals = _completable_actions(subparser)
        if not options and not positionals:
            continue
        specs = [_zsh_spec(a) for a in (*options, *positionals)]
        body = " \\\n                ".join(specs)
        arms.append(
            "        "
            + name
            + ")\n            _arguments \\\n                "
            + body
            + "\n            ;;"
        )

    return _ZSH_TEMPLATE.replace("__SUBCMDS__", subcmds).replace("__ARMS__", "\n".join(arms))


def _bash_value_lines(positionals: list[argparse.Action], indent: str) -> list[str]:
    """Return bash completion lines for the first positional with a completer or choices."""
    for action in positionals:
        completer = getattr(action, "completer", None)
        if completer == "git_heads":
            fmt = "--format='%(refname:strip=2)'"
            return [
                indent + f"local branches=$(git for-each-ref {fmt} refs/heads/)",
                indent + 'COMPREPLY=($(compgen -W "$branches" -- "$cur"))',
            ]
        if completer == "directories":
            return [indent + 'COMPREPLY=($(compgen -d -- "$cur"))']
        if action.choices:
            words = " ".join(action.choices)
            return [indent + 'COMPREPLY=($(compgen -W "' + words + '" -- "$cur"))']
    return []


def _render_bash(parser: argparse.ArgumentParser) -> str:
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    arms = []
    for name, subparser in sub.choices.items():
        options, positionals = _completable_actions(subparser)
        if not options and not positionals:
            continue
        option_words = " ".join(opt for a in options for opt in a.option_strings)
        positional_lines = _bash_value_lines(positionals, " " * 16)
        if option_words and positional_lines:
            lines = [
                '            if [[ "$cur" == -* ]]; then',
                '                COMPREPLY=($(compgen -W "' + option_words + '" -- "$cur"))',
                "            else",
                *positional_lines,
                "            fi",
            ]
        elif option_words:
            lines = ['            COMPREPLY=($(compgen -W "' + option_words + '" -- "$cur"))']
        else:
            lines = _bash_value_lines(positionals, " " * 12)
        arms.append("        " + name + ")\n" + "\n".join(lines) + "\n            ;;")

    return _BASH_TEMPLATE.replace("__SUBCMDS__", " ".join(sub.choices)).replace(
        "__ARMS__", "\n".join(arms)
    )


def _render_completions(parser: argparse.ArgumentParser, shell: str) -> str:
    """Render the zsh or bash completion script derived from `parser`."""
    return _render_zsh(parser) if shell == "zsh" else _render_bash(parser)


def _set_completer(action: argparse.Action, tag: str) -> None:
    """Attach a shell completer tag to `action` via `__dict__`."""
    action.__dict__["completer"] = tag


def _escape_roff_line(raw: str) -> str:
    """Escape backslashes, literal quotes, and leading roff request markers on one help line."""
    escaped = raw.replace("\\", "\\e").replace("`", "\\(ga").replace("'", "\\(aq")
    if escaped.startswith((".", "'")):
        return "\\&" + escaped
    return escaped


def _render_manpage(parser: argparse.ArgumentParser) -> str:
    """Render a fixed-width roff man page from the parser's formatted help text."""
    prev_columns = os.environ.get("COLUMNS")
    os.environ["COLUMNS"] = _MANPAGE_COLUMNS
    try:
        help_text = parser.format_help()
    finally:
        if prev_columns is None:
            del os.environ["COLUMNS"]
        else:
            os.environ["COLUMNS"] = prev_columns

    body = "\n".join(_escape_roff_line(raw) for raw in help_text.split("\n"))

    return (
        ".TH GIT-TREE 1\n"
        ".SH NAME\n"
        "git-tree \\- Cascading rebase tool for branch dependency chains\n"
        ".SH DESCRIPTION\n"
        ".nf\n"
        f"{body}"
        ".fi\n"
    )
