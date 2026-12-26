"""The layering of `git_tree/` is an invariant, not a convention: this test is what checks it.

`RANK` below gives every module a rank and allows imports only into a strictly lower rank, which is
what keeps the package acyclic. Modules are parsed with `ast` rather than imported: importing them
proves nothing (Python tolerates plenty of cycles at runtime, and a failure would name an
ImportError rather than the offending edge), and it would miss deferred imports entirely.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "git_tree"
TESTS = Path(__file__).resolve().parent
_SUPPRESSION_RE = re.compile(r"\b(?:noqa|type:\s*ignore|ty:\s*ignore)\b", re.IGNORECASE)

RANK = {
    "_errors": 0,
    "_registry": 0,
    "_render": 0,
    "_git": 1,
    "_prompt": 1,
    "_skills": 1,
    "_worktree": 2,
    "_graph": 3,
    "_display": 4,
    "_guards": 4,
    "_engine": 4,
    "_split": 4,
    "_cmd_install": 5,
    "_cmd_skills": 5,
    "_cmd_tree": 5,
    "_cmd_branch": 5,
    "_cmd_continue": 5,
    "_cmd_attach": 5,
    "_cmd_detach": 5,
    "_cmd_remove": 5,
    "_cmd_rebuild": 5,
    "_cmd_propagate": 5,
    "_cmd_rebase": 5,
    "_cmd_split_child": 5,
    "_cmd_split_parent": 5,
    "_cmd_push": 5,
    "_cmd_log": 5,
    "cli": 6,
}

# `__init__.py` holds nothing but the side-effect imports that run the `@subcommand` decorators,
# and `__main__.py` is a two-line shim whose whole job is to call `cli:main`, so it is the single
# legitimate importer of `cli`. Neither carries code that could belong to a layer. Since that puts
# `__init__.py` outside the rank checks, `test_package_init_imports_only_command_modules` below
# covers its edges instead.
NOT_LAYERED = {"__init__.py", "__main__.py"}


def _modules() -> dict[str, Path]:
    """Every layered module on disk, by bare name.

    Globbed rather than listed, so a module added later is checked by default: it lands with no
    declared rank and `test_every_module_has_a_declared_rank` says so.
    """
    return {p.stem: p for p in sorted(PACKAGE.glob("*.py")) if p.name not in NOT_LAYERED}


def _imports_from_source(source: str) -> set[str]:
    """Return the sibling modules imported in `source`, by bare name."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.level and node.module:
                found.add(node.module.split(".")[0])
            elif node.level or node.module == "git_tree":
                found.update(alias.name for alias in node.names)
            elif node.module and node.module.startswith("git_tree."):
                found.add(node.module.split(".")[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("git_tree."):
                    found.add(alias.name.split(".")[1])
    return found


def _imports(path: Path) -> set[str]:
    """The sibling modules `path` imports, by bare name.

    Walks the whole tree rather than the top level, so a function-local import cannot smuggle in a
    back-edge, and counts imports under `if TYPE_CHECKING:` too: a type-only edge is still an edge
    for anyone reading the package, and still closes a cycle on paper.
    """
    return _imports_from_source(path.read_text())


def _edges() -> list[tuple[str, str]]:
    """Every intra-package import as a `(source, target)` pair, in a stable order."""
    return [(src, dst) for src, path in _modules().items() for dst in sorted(_imports(path))]


def _rank_violations(edges: list[tuple[str, str]]) -> list[str]:
    """Return rank-order violations for `(source, target)` intra-package edges."""
    violations: list[str] = []
    for src, dst in edges:
        if dst not in RANK:
            violations.append(f"{src}(L{RANK[src]}) -> {dst}(no rank): unknown target")
        elif RANK[dst] > RANK[src]:
            violations.append(f"{src}(L{RANK[src]}) -> {dst}(L{RANK[dst]}): back-edge")
        elif RANK[dst] == RANK[src]:
            violations.append(f"{src}(L{RANK[src]}) -> {dst}(L{RANK[dst]}): same-rank")
    return violations


def _has_assert_never_default(node: ast.Match) -> bool:
    """Return whether `node` ends with unguarded `case _: assert_never(<subject>)`."""
    if not node.cases:
        return False
    last = node.cases[-1]
    if last.guard is not None:
        return False
    if not (
        isinstance(last.pattern, ast.MatchAs)
        and last.pattern.pattern is None
        and last.pattern.name is None
    ):
        return False
    if len(last.body) != 1 or not isinstance(last.body[0], ast.Expr):
        return False
    call = last.body[0].value
    if not isinstance(call, ast.Call) or len(call.args) != 1 or call.keywords:
        return False
    callee = call.func
    is_assert_never = (isinstance(callee, ast.Name) and callee.id == "assert_never") or (
        isinstance(callee, ast.Attribute) and callee.attr == "assert_never"
    )
    return is_assert_never and ast.dump(call.args[0]) == ast.dump(node.subject)


def _match_violations(source: str, label: str = "<source>") -> list[str]:
    """Return locations of `match` statements missing a final `case _: assert_never(subject)`."""
    return [
        f"{label}:{node.lineno}"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Match) and not _has_assert_never_default(node)
    ]


def _comments(source: str) -> list[tuple[int, str]]:
    """Return `(line, text)` for every COMMENT token in `source`."""
    return [
        (tok.start[0], tok.string.strip())
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.COMMENT
    ]


def _comment_violations(source: str, label: str = "<source>") -> list[str]:
    """Return every comment found in `source`."""
    return [f"{label}:{line}: {text}" for line, text in _comments(source)]


def _suppression_violations(source: str, label: str = "<source>") -> list[str]:
    """Return lint or type-checker suppression comments found in `source`."""
    return [
        f"{label}:{line}: {text}"
        for line, text in _comments(source)
        if _SUPPRESSION_RE.search(text)
    ]


def test_every_module_has_a_declared_rank() -> None:
    on_disk = set(_modules())
    unranked = sorted(on_disk - set(RANK))
    assert not unranked, (
        f"modules on disk with no declared rank: {unranked}. Give each one a rank in RANK in "
        "tests/test_repo_structure.py; until then its imports go unchecked."
    )
    vanished = sorted(set(RANK) - on_disk)
    assert not vanished, (
        f"ranked modules that no longer exist: {vanished}. Drop them from RANK in "
        "tests/test_repo_structure.py."
    )


def test_imports_only_reach_strictly_lower_ranks() -> None:
    violations = _rank_violations(_edges())
    assert not violations, (
        "imports must go to a strictly lower rank: "
        + "; ".join(violations)
        + ". Move the shared code down a layer rather than adding the edge."
    )


def test_rank_checker_rejects_same_rank_and_back_edge_imports() -> None:
    same_rank = "from git_tree._guards import inspect_worktree_hazards\n"
    same_rank_edges = [("_engine", dst) for dst in sorted(_imports_from_source(same_rank))]
    assert _rank_violations(same_rank_edges) == ["_engine(L4) -> _guards(L4): same-rank"]

    deferred_same_rank = (
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import _git\n"
    )
    deferred_edges = [("_prompt", dst) for dst in sorted(_imports_from_source(deferred_same_rank))]
    assert _rank_violations(deferred_edges) == ["_prompt(L1) -> _git(L1): same-rank"]

    back_edge = "import git_tree._worktree\n"
    back_edges = [("_git", dst) for dst in sorted(_imports_from_source(back_edge))]
    assert _rank_violations(back_edges) == ["_git(L1) -> _worktree(L2): back-edge"]

    lower_rank = "from git_tree._graph import discover\n"
    lower_edges = [("_engine", dst) for dst in sorted(_imports_from_source(lower_rank))]
    assert _rank_violations(lower_edges) == []


def test_nothing_imports_the_cli_surface() -> None:
    importers = sorted({src for src, dst in _edges() if dst == "cli"})
    assert not importers, (
        f"modules importing cli: {importers}. cli(L6) imports every command module to build the "
        "parser, so any edge back into it is a cycle; the shared name belongs one layer down."
    )


def test_no_command_module_imports_another_command_module() -> None:
    violations = [
        f"{src}(L{RANK[src]}) -> {dst}(L{RANK[dst]})"
        for src, dst in _edges()
        if src.startswith("_cmd_") and dst.startswith("_cmd_")
    ]
    assert not violations, (
        "command modules must not import each other: "
        + "; ".join(violations)
        + ". A helper two commands share belongs below L5 (such as _guards, _engine, or _skills), "
        "which is what keeps the command layer flat."
    )


def _command_module_names() -> set[str]:
    """Subcommand names implied by the files on disk: `_cmd_remove.py` -> `remove`.

    `tree` is excluded: `cmd_tree` is the parser's no-subcommand default
    (`parser.set_defaults(func=cmd_tree)`), not a subcommand, so it is deliberately undecorated
    and absent from `__init__.py`.
    """
    return {p.stem.removeprefix("_cmd_") for p in PACKAGE.glob("_cmd_*.py")} - {"tree"}


def test_every_command_module_is_registered() -> None:
    # Import the package and NOTHING else. Importing the `_cmd_*` modules here would run their
    # decorators during the test, so registration would always succeed and the failure this
    # exists to catch -- a command module missing from `__init__.py`, which is now the only thing
    # tying it into the program -- would be masked.
    import git_tree
    from git_tree._registry import COMMANDS

    assert git_tree  # the import above is the point; keep it from reading as unused
    registered = {c.name for c in COMMANDS}
    expected = {name.replace("_", "-") for name in _command_module_names()}
    missing = sorted(expected - registered)
    # Subset, never equality: the registry holds 11 entries after `import git_tree` and 13 once
    # anything in the session has imported `git_tree.cli`, which would make an exact assertion
    # depend on test ordering.
    assert not missing, (
        f"command modules not registered: {missing}. Each needs a @subcommand decorator on its "
        "handler and an import line in git_tree/__init__.py."
    )


def test_every_subparser_dispatches_to_its_own_handler() -> None:
    # `-h` byte-identity cannot catch a mis-wired handler: a decorator naming the wrong command
    # produces identical help text and identical completion scripts. Most commands are never
    # dispatched through main() in the suite either, so assert the mapping directly.
    import argparse
    from importlib import import_module

    from git_tree._cmd_tree import cmd_tree
    from git_tree.cli import _build_parser

    parser = _build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    wrong = []
    for name in sorted(_command_module_names()):
        cmd_name = name.replace("_", "-")
        want = getattr(import_module(f"git_tree._cmd_{name}"), f"cmd_{name}")
        got = sub.choices[cmd_name].get_default("func")
        if got is not want:
            wrong.append(f"{cmd_name} -> {got!r}, expected {want!r}")
    # These two must set no func of their own: main() dispatches them by name, before the
    # args.func path, because they write non-envelope output and cmd_manpage takes the parser.
    # `set_defaults` on the top-level parser does not propagate onto a subparser, so their own
    # default is None; at parse time `args.func` still resolves to the top-level cmd_tree, which
    # main() never consults for them.
    for name in ("completions", "manpage"):
        got = sub.choices[name].get_default("func")
        if got is not None:
            wrong.append(f"{name} -> {got!r}, expected no func of its own")
    assert not wrong, "subparsers wired to the wrong handler: " + "; ".join(wrong)
    assert parser.parse_args(["completions", "zsh"]).func is cmd_tree


def test_package_init_imports_only_command_modules() -> None:
    # `__init__.py` is in NOT_LAYERED, so the rank test never sees its edges. Harmless when it was
    # empty; now that it holds imports, an `import git_tree.cli` there would be a real cycle.
    imported = _imports(PACKAGE / "__init__.py")
    expected = {f"_cmd_{n}" for n in _command_module_names()}
    assert imported == expected, (
        f"git_tree/__init__.py should import exactly the command modules. "
        f"Missing: {sorted(expected - imported)}. Unexpected: {sorted(imported - expected)}."
    )


def test_every_match_statement_is_exhaustive() -> None:
    violations = [
        v
        for path in sorted(PACKAGE.rglob("*.py"))
        for v in _match_violations(path.read_text(), label=path.name)
    ]
    assert not violations, (
        "match statements must end with `case _: assert_never(<subject>)`: " + "; ".join(violations)
    )


def test_match_checker_rejects_non_exhaustive_match() -> None:
    missing_default = "match x:\n    case 1:\n        pass\n"
    assert _match_violations(missing_default, label="missing") == ["missing:1"]

    non_assert_never = "match x:\n    case 1:\n        pass\n    case _:\n        pass\n"
    assert _match_violations(non_assert_never, label="non_an") == ["non_an:1"]

    wrong_subject = "match x:\n    case 1:\n        pass\n    case _:\n        assert_never(y)\n"
    assert _match_violations(wrong_subject, label="wrong_subj") == ["wrong_subj:1"]

    guarded_default = (
        "match x:\n    case 1:\n        pass\n    case _ if flag:\n        assert_never(x)\n"
    )
    assert _match_violations(guarded_default, label="guarded") == ["guarded:1"]

    binding_default = (
        "match x:\n    case 1:\n        pass\n    case other:\n        assert_never(other)\n"
    )
    assert _match_violations(binding_default, label="binding") == ["binding:1"]

    valid = "match x:\n    case 1:\n        pass\n    case _:\n        assert_never(x)\n"
    assert _match_violations(valid) == []

    valid_qualified = (
        "match obj.kind:\n    case 1:\n        pass\n    case _:\n"
        "        typing.assert_never(obj.kind)\n"
    )
    assert _match_violations(valid_qualified) == []


def test_no_comments_in_package() -> None:
    root = PACKAGE.parent
    violations = [
        v
        for path in sorted(PACKAGE.rglob("*.py"))
        for v in _comment_violations(path.read_text(), label=str(path.relative_to(root)))
    ]
    assert not violations, (
        "comments are disallowed in git_tree/ (use clear names, one-sentence docstrings, or "
        "docs/architecture.md): " + "; ".join(violations)
    )


def test_comment_checker_rejects_comments_and_allows_strings() -> None:
    assert _comment_violations("# standalone\nx = 1\n", label="planted") == [
        "planted:1: # standalone"
    ]
    assert _comment_violations("x = 1  # inline\n", label="planted") == ["planted:1: # inline"]

    safe = (
        '"""Docstring with # hash."""\n'
        's1 = "# not a comment"\n'
        "s2 = f'{1} # inside f-string'\n"
        's3 = """\n# multiline string\n"""\n'
    )
    assert _comment_violations(safe) == []


def test_no_lint_or_type_suppressions() -> None:
    root = PACKAGE.parent
    paths = sorted(PACKAGE.rglob("*.py")) + sorted(TESTS.rglob("*.py"))
    violations = [
        v
        for path in paths
        for v in _suppression_violations(path.read_text(), label=str(path.relative_to(root)))
    ]
    assert not violations, (
        "lint and type-checker suppression comments are disallowed: " + "; ".join(violations)
    )


def test_suppression_checker_rejects_noqa_and_type_ignores() -> None:
    for comment in (
        "x = 1  # noqa\n",
        "x = 1  # noqa: F401\n",
        "# ruff: noqa\n",
        "x = 1  # type: ignore\n",
        "x = 1  # type: ignore[arg-type]\n",
        "x = 1  # ty: ignore\n",
        "x = 1  # ty: ignore[invalid-argument-type]\n",
    ):
        assert _suppression_violations(comment), f"expected violation for {comment!r}"

    safe = '# regular comment\ns1 = "# noqa: F401"\ns2 = "# type: ignore"\ns3 = "# ty: ignore"\n'
    assert _suppression_violations(safe) == []
