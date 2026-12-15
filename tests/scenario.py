"""Replay a docpull project scenario offline and write reviewable evidence.

    uv run --locked --all-extras python -m tests.scenario run SCENARIO.yaml --out DIR

The site is served by ``tests.offline_site`` patches, installed in-process for
the run only; the SSRF guard in ``src`` is untouched. See tests/scenarios/README.md.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import io
import json
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from tests.offline_site import edit_config, install_site, make_project, page

TAIL_LINES = 40
LOCK_FILE = ".docpull/context.lock.json"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(_Strict):
    name: str
    url: str
    discover: bool = False
    discovered_urls: list[str] = Field(default_factory=list)


class Expect(_Strict):
    exit: int | None = None
    status: str | None = None
    lock: Literal["moved", "kept", "absent"] | None = None
    lock_has: list[str] = Field(default_factory=list)
    lock_lacks: list[str] = Field(default_factory=list)


class Step(_Strict):
    name: str | None = None
    pages: dict[str, str | int | None] = Field(default_factory=dict)
    run: list[str]
    expect: Expect | None = None

    @field_validator("run", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value

    @field_validator("run")
    @classmethod
    def _not_empty(cls, value: list[str]) -> list[str]:
        if not value or not all(command.strip() for command in value):
            raise ValueError("run needs at least one non-empty docpull command")
        return value


class Scenario(_Strict):
    name: str
    description: str | None = None
    sources: list[Source] = Field(default_factory=list)
    steps: list[Step] = Field(min_length=1)


class ScenarioError(Exception):
    pass


def load_scenario(path: Path) -> Scenario:
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as err:
        raise ScenarioError(f"{path}: cannot read scenario: {err}") from err
    try:
        return Scenario.model_validate(data)
    except ValidationError as err:
        lines = [
            f"  {'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['msg']}"
            for item in err.errors()
        ]
        raise ScenarioError(f"{path}: invalid scenario\n" + "\n".join(lines)) from None


def _body(value: str | int) -> str | int:
    """An int is a status code; text starting with ``<`` is sent as is; other text becomes a page."""
    if isinstance(value, int) or value.lstrip().startswith("<"):
        return value
    return page(value)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _lock_state(root: Path) -> dict[str, Any]:
    lock = _read_json(root / LOCK_FILE)
    if not isinstance(lock, dict):
        return {"run_id": None, "lock_hash": None, "urls": []}
    run_id = lock.get("run_id")
    urls: list[str] = []
    documents = root / f".docpull/runs/{run_id}/documents.jsonl"
    if isinstance(run_id, str) and documents.exists():
        for line in documents.read_text().splitlines():
            if line.strip():
                urls.append(json.loads(line)["url"])
    return {"run_id": run_id, "lock_hash": lock.get("lock_hash"), "urls": sorted(set(urls))}


def _run_ids(root: Path) -> set[str]:
    runs = root / ".docpull/runs"
    return {item.name for item in runs.iterdir() if item.is_dir()} if runs.exists() else set()


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL_LINES:])


@contextlib.contextmanager
def _in_dir(path: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def _invoke(argv: list[str]) -> tuple[int, str, str]:
    from docpull.cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        except Exception as exc:  # noqa: BLE001 - a crash is evidence, not a runner failure
            print(f"uncaught {type(exc).__name__}: {exc}", file=sys.stderr)
            code = 99
    return int(code or 0), out.getvalue(), err.getvalue()


def _check(
    expect: Expect, *, exit_code: int, status: str | None, before: dict[str, Any], after: dict[str, Any]
) -> list[str]:
    failures: list[str] = []
    if expect.exit is not None and exit_code != expect.exit:
        failures.append(f"exit {exit_code} != {expect.exit}")
    if expect.status is not None and status != expect.status:
        failures.append(f"status {status} != {expect.status}")
    if expect.lock is not None:
        if after["run_id"] is None:
            actual = "absent"
        else:
            actual = "kept" if after["run_id"] == before["run_id"] else "moved"
        if actual != expect.lock:
            failures.append(f"lock {actual} != {expect.lock}")
    failures += [f"lock lacks {url}" for url in expect.lock_has if url not in after["urls"]]
    failures += [f"lock has {url}" for url in expect.lock_lacks if url in after["urls"]]
    return failures


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "step"


def _create_project(root: Path, sources: list[Source]) -> None:
    from docpull import project as project_module

    make_project(root)
    for source in sources:
        project_module.add_source(source.url, name=source.name, discover=source.discover, root=root)
        if source.discovered_urls:

            def pin(config: dict[str, Any], source: Source = source) -> None:
                entry = next(item for item in config["sources"] if item["name"] == source.name)
                entry["discovered_urls"] = source.discovered_urls

            edit_config(root, pin)


def _read_text(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def _newest_run(root: Path, before: set[str]) -> Path | None:
    runs = root / ".docpull/runs"
    new = sorted(_run_ids(root) - before, key=lambda run_id: (runs / run_id).stat().st_mtime)
    return runs / new[-1] if new else None


def _moved(before: dict[str, Any], after: dict[str, Any]) -> str:
    if before == after:
        return "-"
    return "yes" if after["run_id"] != before["run_id"] else "hash"


def _verdict(failures: list[str] | None) -> str:
    if failures is None:
        return "-"
    return "FAIL: " + "; ".join(failures) if failures else "pass"


def _run_command(root: Path, command: str) -> dict[str, Any]:
    """Run one docpull command in ``root`` and return what changed."""
    argv = shlex.split(command)
    if argv[:1] == ["docpull"]:
        argv = argv[1:]
    before, runs_before = _lock_state(root), _run_ids(root)
    config_before = _read_text(root / "docpull.yaml")
    with _in_dir(root):
        exit_code, stdout, stderr = _invoke(argv)
    after = _lock_state(root)
    run_dir = _newest_run(root, runs_before)
    run_json = _read_json(run_dir / "run.json") if run_dir else None
    return {
        "argv": argv,
        "exit": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "before": before,
        "after": after,
        "moved": _moved(before, after),
        "run_json": run_json,
        "status": run_json.get("status") if isinstance(run_json, dict) else None,
        "errors": _read_text(run_dir / "errors.jsonl") if run_dir else "",
        "config_diff": "".join(
            difflib.unified_diff(
                config_before.splitlines(keepends=True),
                _read_text(root / "docpull.yaml").splitlines(keepends=True),
                "docpull.yaml (before)",
                "docpull.yaml (after)",
            )
        ),
    }


def _write_evidence(directory: Path, record: dict[str, Any], expect: Expect | None, failures: Any) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        "command.txt": f"docpull {shlex.join(record['argv'])}\nexit: {record['exit']}\n",
        "stdout.txt": _tail(record["stdout"]) + "\n",
        "stderr.txt": _tail(record["stderr"]) + "\n",
        "run.json": json.dumps(record["run_json"], indent=2, sort_keys=True) + "\n",
        "errors.jsonl": record["errors"],
        "lock.json": json.dumps({"before": record["before"], "after": record["after"]}, indent=2) + "\n",
        "docpull.yaml.diff": record["config_diff"],
        "expect.json": json.dumps(
            {"expect": expect.model_dump() if expect else None, "failures": failures}, indent=2
        )
        + "\n",
    }
    for name, text in files.items():
        (directory / name).write_text(text)


def _report(scenario: Scenario, rows: list[list[str]], passed: bool) -> str:
    header = ["step", "command", "exit", "status", "lock moved", "expect"]
    table = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    table += ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in rows]
    return f"# {scenario.name}: {'PASS' if passed else 'FAIL'}\n\n" + "\n".join(table) + "\n"


def run_scenario(scenario: Scenario, out: Path) -> bool:
    """Run every step, write the evidence bundle under ``out``, and return whether all expects held."""
    out.mkdir(parents=True, exist_ok=True)
    rows: list[list[str]] = []
    passed = True
    with tempfile.TemporaryDirectory(prefix="docpull-scenario-") as tmp, pytest.MonkeyPatch.context() as mp:
        root = Path(tmp)
        site = install_site(mp)
        for index, step in enumerate(scenario.steps, start=1):
            for url, value in step.pages.items():
                if value is None:
                    site.pop(url, None)
                else:
                    site[url] = _body(value)
            if index == 1:
                _create_project(root, scenario.sources)
            step_dir = out / f"{index:02d}-{_slug(step.name or step.run[0])}"
            for number, command in enumerate(step.run, start=1):
                record = _run_command(root, command)
                expect = step.expect if number == len(step.run) else None
                failures = None
                if expect:
                    failures = _check(
                        expect,
                        exit_code=record["exit"],
                        status=record["status"],
                        before=record["before"],
                        after=record["after"],
                    )
                    passed = passed and not failures
                _write_evidence(step_dir / f"cmd-{number}", record, expect, failures)
                cells = [str(index), f"`{shlex.join(record['argv'])}`", str(record["exit"])]
                rows.append([*cells, record["status"] or "-", record["moved"], _verdict(failures)])
    (out / "REPORT.md").write_text(_report(scenario, rows, passed))
    return passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.scenario")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run a scenario and write its evidence bundle")
    run.add_argument("scenario", type=Path)
    run.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        scenario = load_scenario(args.scenario)
    except ScenarioError as err:
        print(err, file=sys.stderr)
        return 2
    passed = run_scenario(scenario, args.out)
    print((args.out / "REPORT.md").read_text())
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
