"""Interactive prompts: y/N confirmation and the fzf picker."""

from __future__ import annotations

import subprocess
import sys

from git_tree._errors import ErrorKind, TreeError


def _prompt(message: str) -> str | None:
    """Write `message` to stderr and return the stripped reply, or None on EOF/Ctrl-C."""
    sys.stderr.write(message)
    sys.stderr.flush()
    try:
        return input("").strip()
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return None


def confirm(message: str) -> bool:
    response = _prompt(f"{message} [y/N] ")
    return response is not None and response.lower() in ("y", "yes")


def _require_input(what: str, flag: str, *, no_input: bool) -> None:
    """In --no-input mode, refuse to prompt for `what`, naming the `flag` that supplies it."""
    if no_input:
        raise TreeError(
            f"{what.capitalize()} required under --no-input. Pass {flag}.",
            code=4,
            kind=ErrorKind.INPUT_REQUIRED,
        )


def _proceed(message: str, *, yes: bool, no_input: bool) -> bool:
    """True if the user opted in via --yes or an interactive y/N confirmation."""
    if yes:
        return True
    if no_input:
        raise TreeError(
            "Confirmation required. Pass -y/--yes.", code=4, kind=ErrorKind.CONFIRMATION_REQUIRED
        )
    return confirm(message)


def fzf_select(items: list[str], *, prompt: str = "> ", header: str | None = None) -> list[str]:
    """Single-select an item via fzf, returning a zero- or one-element list."""
    cmd = ["fzf", "--prompt", prompt]
    if header:
        cmd.extend(["--header", header])
    try:
        result = subprocess.run(
            cmd, input="\n".join(items).encode(), capture_output=True, check=True
        )
        return result.stdout.decode().removesuffix("\n").split("\n") if result.stdout else []
    except (subprocess.CalledProcessError, FileNotFoundError, UnicodeError):
        return _fallback_select(items)


def _fallback_select(items: list[str]) -> list[str]:
    """Pick one item from a numbered list when fzf is unavailable, or return empty."""
    print("Select:", file=sys.stderr)
    for i, item in enumerate(items, 1):
        print(f"  {i}. {item}", file=sys.stderr)
    response = _prompt("> ")
    if response is None:
        return []
    if response.isdigit() and 0 <= (idx := int(response) - 1) < len(items):
        return [items[idx]]
    return []


def _select_one(items: list[str], *, prompt: str, header: str) -> str:
    """fzf-pick exactly one item; error (exit 4) if nothing was selected."""
    selected = fzf_select(items, prompt=prompt, header=header)
    if not selected:
        raise TreeError("Nothing selected.", code=4)
    return selected[0]
