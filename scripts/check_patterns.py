"""Fail on IO and error-handling patterns that caused real bugs in docpull.

Rules (each finding names its rule):

- ``splitlines-read``: ``.splitlines()`` on ``read_text()`` output, or on a
  variable read from an ``.ndjson``/``.jsonl`` file. ``str.splitlines`` also
  breaks on U+2028, U+2029, U+0085 and other separators that are legal inside
  JSON strings. Use ``_jsonutil.iter_ndjson`` for records or ``.split("\\n")``.
- ``json-loads-loop``: ``json.loads`` inside a loop over lines. Use
  ``_jsonutil.iter_ndjson``/``read_ndjson``/``iter_ndjson_text``.
- ``json-write-text``: ``write_text``/``write_bytes`` of a JSON or NDJSON
  payload, or ``json.dump`` to an open file. These write in place, so a crash
  leaves a truncated file. Use ``_jsonutil.write_json``/``write_ndjson``.
- ``noqa-reason``: ``# noqa: BLE001`` without a reason. Write
  ``# noqa: BLE001 - <why a broad catch is needed here>``.

Allow a single line with a trailing comment that gives a reason:

    something()  # check-patterns: allow json-write-text - <reason>

An allow without a reason, or naming an unknown rule, is itself an error.

Usage: ``python scripts/check_patterns.py [paths...]``; with no paths it
checks src/, scripts/, bench/src/ and tools/.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATHS = ("src", "scripts", "bench/src", "tools")
RULES = ("splitlines-read", "json-loads-loop", "json-write-text", "noqa-reason")
# The helpers that implement the one sanctioned way to do each thing.
EXEMPT = {
    "json-loads-loop": ("_jsonutil.py",),
    "json-write-text": ("_jsonutil.py", "_fileutil.py"),
}
JSON_SUFFIX_RE = re.compile(r"\.(?:json|ndjson|jsonl)\b")
NDJSON_SUFFIX_RE = re.compile(r"\.(?:ndjson|jsonl)\b")
ALLOW_RE = re.compile(r"#\s*check-patterns:\s*allow\s+(?P<rule>[\w-]+)(?P<rest>.*)$")
NOQA_BLE_RE = re.compile(r"#\s*noqa:\s*(?P<codes>[A-Z0-9, ]*BLE001[A-Z0-9, ]*)(?P<rest>.*)$")
REASON_RE = re.compile(r"^\s*(?:-|—|:)\s*\S")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.message}"


def _strings(node: ast.AST) -> Iterator[str]:
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def _mentions(node: ast.AST, pattern: re.Pattern[str]) -> bool:
    return any(pattern.search(value) for value in _strings(node))


def _is_attr_call(node: ast.AST, *names: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in names


def _is_json_call(node: ast.AST, name: str) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == name:
        return isinstance(func.value, ast.Name) and func.value.id in {"json", "_json"}
    return False


def _contains_json_call(node: ast.AST, name: str) -> bool:
    return any(_is_json_call(child, name) for child in ast.walk(node))


class _Scope:
    """Assignments seen so far in one function (or module) body, by name."""

    def __init__(self) -> None:
        self.values: dict[str, ast.AST] = {}

    def resolve(self, node: ast.AST) -> ast.AST:
        if isinstance(node, ast.Name) and node.id in self.values:
            return self.values[node.id]
        return node


class _Checker(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.name = Path(path).name
        self.findings: list[Finding] = []
        self.scopes: list[_Scope] = [_Scope()]
        # Names bound to open file handles (``with open(...) as fh``), and those opened for writing.
        self.handles: list[set[str]] = [set()]
        self.write_handles: list[set[str]] = [set()]

    # -- scope bookkeeping -------------------------------------------------

    def _enter(self, node: ast.AST) -> None:
        self.scopes.append(_Scope())
        self.handles.append(set())
        self.write_handles.append(set())
        self.generic_visit(node)
        self.scopes.pop()
        self.handles.pop()
        self.write_handles.pop()

    visit_FunctionDef = _enter  # noqa: N815
    visit_AsyncFunctionDef = _enter  # noqa: N815
    visit_Lambda = _enter  # noqa: N815

    @property
    def scope(self) -> _Scope:
        return self.scopes[-1]

    def _record(self, target: ast.AST, value: ast.AST) -> None:
        if isinstance(target, ast.Name):
            # Resolve through one level so ``p = d / "x.ndjson"; t = p.read_text()`` links up.
            self.scope.values[target.id] = value

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        for target in node.targets:
            self._record(target, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is not None:
            self._record(node.target, node.value)

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            if isinstance(item.optional_vars, ast.Name) and self._is_open(item.context_expr):
                self.handles[-1].add(item.optional_vars.id)
                if self._open_mode(item.context_expr).startswith("w"):
                    self.write_handles[-1].add(item.optional_vars.id)
                self._record(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    visit_AsyncWith = visit_With  # noqa: N815

    def _add(self, node: ast.AST, rule: str, message: str) -> None:
        if self.name in EXEMPT.get(rule, ()):
            return
        self.findings.append(Finding(self.path, getattr(node, "lineno", 0), rule, message))

    # -- predicates ----------------------------------------------------------

    @staticmethod
    def _is_open(node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        return (isinstance(func, ast.Name) and func.id == "open") or (
            isinstance(func, ast.Attribute) and func.attr == "open"
        )

    @staticmethod
    def _open_mode(node: ast.AST) -> str:
        """The literal mode of an ``open(path, mode)``/``path.open(mode)`` call, default "r"."""
        assert isinstance(node, ast.Call)
        is_builtin = isinstance(node.func, ast.Name)
        args = node.args[1:] if is_builtin else node.args
        mode: ast.AST | None = args[0] if args else None
        for keyword in node.keywords:
            if keyword.arg == "mode":
                mode = keyword.value
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            return mode.value
        return "r"

    def _path_is_ndjson(self, node: ast.AST) -> bool:
        node = self.scope.resolve(node)
        return _mentions(node, NDJSON_SUFFIX_RE) or any(
            isinstance(child, ast.Name)
            and child.id in self.scope.values
            and _mentions(self.scope.values[child.id], NDJSON_SUFFIX_RE)
            for child in ast.walk(node)
        )

    def _path_is_json(self, node: ast.AST) -> bool:
        node = self.scope.resolve(node)
        return _mentions(node, JSON_SUFFIX_RE) or any(
            isinstance(child, ast.Name)
            and child.id in self.scope.values
            and _mentions(self.scope.values[child.id], JSON_SUFFIX_RE)
            for child in ast.walk(node)
        )

    def _is_lines_source(self, node: ast.AST) -> bool:
        """Is ``node`` an iterable of text lines?"""
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "enumerate":
            return bool(node.args) and self._is_lines_source(node.args[0])
        if _is_attr_call(node, "splitlines", "readlines"):
            return True
        if _is_attr_call(node, "split") and isinstance(node, ast.Call) and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and arg.value in ("\n", b"\n"):
                return True
        if self._is_open(node):
            return True
        if isinstance(node, ast.Attribute) and node.attr == "stdin":
            return True
        if isinstance(node, ast.Name):
            if node.id in self.handles[-1]:
                return True
            value = self.scope.values.get(node.id)
            if value is not None and value is not node:
                return self._is_lines_source(value)
        return False

    # -- rules ---------------------------------------------------------------

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "splitlines":
            receiver = func.value
            if _is_attr_call(receiver, "read_text"):
                self._add(node, "splitlines-read", 'read_text().splitlines(); use .split("\\n")')
            elif isinstance(receiver, ast.Name):
                value = self.scope.values.get(receiver.id)
                if (
                    value is not None
                    and _is_attr_call(value, "read_text")
                    and isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Attribute)
                    and self._path_is_ndjson(value.func.value)
                ):
                    self._add(node, "splitlines-read", "splitlines() on NDJSON text; use iter_ndjson")
        if isinstance(func, ast.Attribute) and func.attr in ("write_text", "write_bytes") and node.args:
            payload = self.scope.resolve(node.args[0])
            if _contains_json_call(payload, "dumps") or self._path_is_json(func.value):
                self._add(node, "json-write-text", f"{func.attr} of JSON; use write_json/write_ndjson")
        if _is_json_call(node, "dump") and not self._is_std_stream(
            node.args[1] if len(node.args) > 1 else None
        ):
            self._add(node, "json-write-text", "json.dump to a file; use write_json/write_ndjson")
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "write"
            and isinstance(func.value, ast.Name)
            and func.value.id in self.write_handles[-1]
            and node.args
            and _contains_json_call(self.scope.resolve(node.args[0]), "dumps")
        ):
            self._add(
                node, "json-write-text", "JSON written to a file opened 'w'; use write_json/write_ndjson"
            )
        self.generic_visit(node)

    @staticmethod
    def _is_std_stream(node: ast.AST | None) -> bool:
        return isinstance(node, ast.Attribute) and node.attr in ("stdout", "stderr")

    def _check_loop(self, loop: ast.AST, iters: Iterable[ast.AST], body: Iterable[ast.AST]) -> None:
        if not any(self._is_lines_source(it) for it in iters):
            return
        for part in body:
            for child in ast.walk(part):
                if _is_json_call(child, "loads"):
                    self._add(child, "json-loads-loop", "json.loads over lines; use iter_ndjson")
                    return

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        self._check_loop(node, [node.iter], node.body)
        self.generic_visit(node)

    visit_AsyncFor = visit_For  # noqa: N815

    def _visit_comp(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) -> None:
        if isinstance(node, ast.DictComp):
            body: list[ast.AST] = [node.key, node.value]
        else:
            body = [node.elt]
        body.extend(cond for gen in node.generators for cond in gen.ifs)
        self._check_loop(node, [gen.iter for gen in node.generators], body)
        self.generic_visit(node)

    visit_ListComp = _visit_comp  # noqa: N815
    visit_SetComp = _visit_comp  # noqa: N815
    visit_GeneratorExp = _visit_comp  # noqa: N815
    visit_DictComp = _visit_comp  # noqa: N815


def _comments(source: str) -> Iterator[tuple[int, str]]:
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                yield token.start[0], token.string
    except (tokenize.TokenError, SyntaxError):
        return


def check_source(source: str, path: str) -> list[Finding]:
    """Return the findings for one file's source text."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as err:
        return [Finding(path, err.lineno or 0, "syntax", str(err.msg))]
    checker = _Checker(path)
    checker.visit(tree)
    findings = checker.findings

    allows: dict[int, set[str]] = {}
    errors: list[Finding] = []
    for line, comment in _comments(source):
        allow = ALLOW_RE.search(comment)
        if allow:
            rule = allow.group("rule")
            if rule not in RULES:
                errors.append(Finding(path, line, "allow", f"unknown rule {rule!r}"))
            elif not REASON_RE.match(allow.group("rest")):
                errors.append(Finding(path, line, "allow", f"allow {rule} needs a reason: '- <why>'"))
            else:
                allows.setdefault(line, set()).add(rule)
        noqa = NOQA_BLE_RE.search(comment)
        if noqa and not REASON_RE.match(noqa.group("rest")):
            errors.append(Finding(path, line, "noqa-reason", "noqa: BLE001 needs a reason: '- <why>'"))
    kept = [f for f in findings if f.rule not in allows.get(f.line, set())]
    return sorted(kept + errors, key=lambda f: (f.line, f.rule))


def iter_files(paths: Iterable[str]) -> Iterator[Path]:
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = ROOT / path
        if path.is_file() and path.suffix == ".py":
            yield path
        elif path.is_dir():
            yield from sorted(p for p in path.rglob("*.py") if ".venv" not in p.parts)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    findings: list[Finding] = []
    for path in iter_files(args or DEFAULT_PATHS):
        try:
            display = str(path.relative_to(ROOT))
        except ValueError:
            display = str(path)
        findings.extend(check_source(path.read_text(encoding="utf-8"), display))
    for finding in findings:
        print(finding)
    if findings:
        print(f"check_patterns: {len(findings)} finding(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
