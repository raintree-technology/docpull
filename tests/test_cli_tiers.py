"""CLI tiers: root help shows core and packs, ``help --all`` shows everything."""

from __future__ import annotations

import pytest

from docpull.cli import create_parser
from docpull.cli import main as cli_main
from docpull.surface import CLI_TIERS, PUBLIC_CLI_COMMANDS

CORE = ["init", "add", "sync", "query", "impact", "ci", "outdated", "update", "remove", "install", "status"]
PACKS = ["pack", "research", "graph", "export"]
EXPERIMENTAL = {"render", "screenshot-pack", "share", "policy-pack"}


def _run(argv: list[str]) -> int:
    try:
        return cli_main(argv)
    except SystemExit as exc:
        return int(exc.code or 0)


def _section(text: str, title: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index(f"{title}:") + 1
    names: list[str] = []
    for line in lines[start:]:
        if not line.startswith("  "):
            break
        names.append(line.split()[0])
    return names


def test_tier_assignment() -> None:
    by_name = {command.name: command for command in PUBLIC_CLI_COMMANDS}
    assert {command.tier for command in PUBLIC_CLI_COMMANDS} <= set(CLI_TIERS)
    assert [name for name in CORE if by_name[name].tier == "core"] == CORE
    assert [name for name in PACKS if by_name[name].tier == "packs"] == PACKS
    assert {c.name for c in PUBLIC_CLI_COMMANDS if c.tier == "core"} == set(CORE)
    assert {c.name for c in PUBLIC_CLI_COMMANDS if c.tier == "packs"} == set(PACKS)
    assert {c.name for c in PUBLIC_CLI_COMMANDS if c.experimental} == EXPERIMENTAL
    assert all(c.tier == "advanced" for c in PUBLIC_CLI_COMMANDS if c.pack_kind)


def test_root_help_shows_core_then_packs_then_more() -> None:
    help_text = create_parser().format_help()
    assert _section(help_text, "Core") == CORE
    assert _section(help_text, "Packs") == ["pack", "pack", "research", "graph", "export"]
    assert "pack build" in help_text
    assert help_text.index("Core:") < help_text.index("Packs:") < help_text.index("More: docpull help --all")
    assert "Advanced:" not in help_text
    assert "(experimental)" not in help_text
    for command in PUBLIC_CLI_COMMANDS:
        if command.pack_kind:
            assert f"  {command.name} " not in help_text


def test_help_all_lists_every_command_by_tier(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(["help", "--all"]) == 0
    out = capsys.readouterr().out
    assert out.index("Core:") < out.index("Packs:") < out.index("Advanced:") < out.index("Pack builders")
    assert _section(out, "Core") == CORE
    listed = {line.split()[0] for line in out.splitlines() if line.startswith("  ")}
    assert {command.name for command in PUBLIC_CLI_COMMANDS} <= listed
    for line in out.splitlines():
        if line.startswith("  ") and line.split()[0] in EXPERIMENTAL:
            assert line.endswith("(experimental)"), line


def test_help_command_and_hidden_aliases_still_route(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(["help", "sync"]) == 0
    assert "docpull sync" in capsys.readouterr().out
    assert _run(["openapi-pack", "--help"]) == 0
    assert "docpull openapi-pack" in capsys.readouterr().out
    assert _run(["deps", "--help"]) == 0
    capsys.readouterr()
