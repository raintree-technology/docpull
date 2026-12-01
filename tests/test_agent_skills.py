"""``docpull skills install`` writes the bundled skill for each agent."""

from __future__ import annotations

from pathlib import Path

import pytest

from docpull.agent_skills import install_skills, run_skills_cli, skill_text

ROOT = Path(__file__).parents[1]


def test_plugin_copy_matches_bundled_skill() -> None:
    plugin = ROOT / "plugin/skills/docpull-web-context/SKILL.md"
    assert plugin.read_text(encoding="utf-8") == skill_text("docpull-web-context")


def test_install_for_every_agent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_skills_cli(["install", "--root", str(tmp_path)]) == 0
    written = set(capsys.readouterr().out.split())
    assert written == {
        ".claude/skills/docpull-web-context/SKILL.md",
        ".agents/skills/docpull-web-context/SKILL.md",
        ".agents/skills/docpull-web-context/agents/openai.yaml",
        ".cursor/rules/docpull-web-context.mdc",
    }
    rule = (tmp_path / ".cursor/rules/docpull-web-context.mdc").read_text(encoding="utf-8")
    assert rule.startswith('---\ndescription: "Use the docpull CLI') and "alwaysApply: false" in rule
    assert "name: docpull-web-context" not in rule
    # Reinstalling identical files is a no-op, not a conflict.
    assert install_skills(["claude"], root=tmp_path)


def test_install_refuses_to_overwrite_edits(tmp_path: Path) -> None:
    install_skills(["claude"], root=tmp_path)
    target = tmp_path / ".claude/skills/docpull-web-context/SKILL.md"
    target.write_text("my edits", encoding="utf-8")
    with pytest.raises(FileExistsError, match="--force"):
        install_skills(["claude"], root=tmp_path)
    assert target.read_text(encoding="utf-8") == "my edits"
    install_skills(["claude"], root=tmp_path, force=True)
    assert target.read_text(encoding="utf-8") == skill_text("docpull-web-context")


def test_skill_only_names_real_cli_flags() -> None:
    text = skill_text("docpull-web-context")
    assert "--json" not in text.split("docpull query", 1)[1].split("\n", 1)[0]
