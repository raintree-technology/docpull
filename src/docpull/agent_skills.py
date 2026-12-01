"""``docpull skills install``: put DocPull's own agent skill where each agent looks for it.

Claude Code reads ``.claude/skills/<name>/SKILL.md``, Codex reads
``.agents/skills/<name>/SKILL.md`` (plus ``agents/openai.yaml``), and Cursor
reads ``.cursor/rules/<name>.mdc``. The skill text ships with the package, so
installing it never touches the network.
"""

from __future__ import annotations

import argparse
import re
import sys
from importlib import resources
from pathlib import Path

from .skill_export import SKILL_AGENTS, SkillAgent, expand_skill_agents

BUNDLED_SKILLS = ("docpull-web-context",)


def skill_text(name: str) -> str:
    if name not in BUNDLED_SKILLS:
        raise ValueError(f"unknown skill {name!r}; choose from {', '.join(BUNDLED_SKILLS)}")
    return resources.files("docpull.skills").joinpath(f"{name}.md").read_text(encoding="utf-8")


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not match:
        return {}, text
    fields = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields, text[match.end() :]


def _targets(name: str, agent: SkillAgent, root: Path) -> dict[Path, str]:
    text = skill_text(name)
    fields, body = _frontmatter(text)
    if agent == "claude":
        return {root / ".claude/skills" / name / "SKILL.md": text}
    if agent == "codex":
        title = "DocPull web context"
        return {
            root / ".agents/skills" / name / "SKILL.md": text,
            root / ".agents/skills" / name / "agents/openai.yaml": (
                "interface:\n"
                f'  display_name: "{title}"\n'
                '  short_description: "Answer from locked, cited web context"\n'
                f'  default_prompt: "Use ${name} to answer from the project\'s locked web context."\n'
                "policy:\n"
                "  allow_implicit_invocation: true\n"
            ),
        }
    description = fields.get("description", "").replace('"', "'")
    return {
        root
        / ".cursor/rules"
        / f"{name}.mdc": f'---\ndescription: "{description}"\nalwaysApply: false\n---\n{body}'
    }


def install_skills(
    agents: list[SkillAgent], *, root: Path | None = None, force: bool = False, name: str = BUNDLED_SKILLS[0]
) -> list[Path]:
    """Write the bundled skill for each agent. Refuses to overwrite a changed file unless ``force``."""
    base = (root or Path.cwd()).resolve()
    planned: dict[Path, str] = {}
    for agent in agents:
        planned.update(_targets(name, agent, base))
    conflicts = [
        path for path, text in planned.items() if path.exists() and path.read_text(encoding="utf-8") != text
    ]
    if conflicts and not force:
        listed = ", ".join(str(path.relative_to(base)) for path in conflicts)
        raise FileExistsError(f"{listed} already exists with other content; pass --force to replace it")
    for path, text in planned.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return list(planned)


def run_skills_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="docpull skills", description="Install DocPull's agent skill for Claude Code, Codex, or Cursor"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    install = sub.add_parser("install", help="Write the skill into this project")
    install.add_argument(
        "--agent",
        action="append",
        help=f"Agent: {', '.join(SKILL_AGENTS)}, or all (repeat or comma-separate; default all)",
    )
    install.add_argument("--root", type=Path, default=None, help="Project root (default: current directory)")
    install.add_argument("--force", action="store_true", help="Replace files that differ")
    show = sub.add_parser("show", help="Print the skill text")
    show.add_argument("name", nargs="?", default=BUNDLED_SKILLS[0], choices=BUNDLED_SKILLS)
    args = parser.parse_args(argv)
    if args.action == "show":
        sys.stdout.write(skill_text(args.name))
        return 0
    try:
        agents = expand_skill_agents(args.agent or ["all"])
        written = install_skills(agents, root=args.root, force=args.force)
    except (ValueError, FileExistsError) as err:
        print(f"docpull skills: {err}", file=sys.stderr)
        return 2
    base = (args.root or Path.cwd()).resolve()
    for path in written:
        print(path.relative_to(base))
    return 0


__all__ = ["BUNDLED_SKILLS", "install_skills", "run_skills_cli", "skill_text"]
