"""``docpull hub``: share locks across repos and agents through a directory.

A hub is any directory every project can write to: a git repository, a mounted
drive, a synced folder. ``docpull hub publish`` writes this project's lock
summary to ``<hub>/projects/<project>.json``:

- page URLs with the content hash each locked,
- claim digests (``claim_id`` to ``value_key``; no values or text),
- the reliance index (which saved outputs cite which claims and pages),
- a digest of the repo it came from, so another repo cannot replace it.

``docpull hub report`` reads every published project and lists pages that
several projects lock at different versions, claims they disagree on, and
which outputs across the org rely on each source. Nothing is fetched and no
page text is copied into the hub.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import platform
import re
import subprocess  # nosec B404
import sys
from pathlib import Path
from typing import Any

from .time_utils import utc_now_iso

logger = logging.getLogger(__name__)

HUB_SCHEMA_VERSION = 1
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class HubError(Exception):
    pass


def project_summary(root: Path) -> dict[str, Any]:
    """What this project locked, as digests, plus its reliance index."""
    from .project import ProjectError, _read_context_lock, project_paths
    from .reliance import build_reliance

    paths = project_paths(root)
    lock = _read_context_lock(paths.context_lock)
    if lock is None:
        raise HubError(f"No context lock at {paths.context_lock}; run `docpull sync` first")
    run_dir = paths.runs / str(lock.get("run_id") or "")
    pages: dict[str, str] = {}
    documents = run_dir / "documents.jsonl"
    if lock.get("run_id"):
        if not documents.exists():
            raise HubError(
                f"The locked run {lock['run_id']} is missing; "
                "run `docpull install --frozen` or `docpull sync` first"
            )
        for line in documents.read_text(encoding="utf-8").split("\n"):
            if line.strip():
                record = json.loads(line)
                if record.get("url"):
                    pages[str(record["url"])] = str(record.get("content_hash") or "")
    claims: dict[str, str] = {}
    claims_file = run_dir / "claims.jsonl"
    if lock.get("run_id") and claims_file.exists():
        for line in claims_file.read_text(encoding="utf-8").split("\n"):
            if line.strip():
                claim = json.loads(line)
                claims[str(claim["claim_id"])] = str(claim["value_key"])
    try:
        reliance = build_reliance(root)
    except (ProjectError, OSError, ValueError) as err:
        logger.warning("Publishing without a reliance index: %s", err)
        reliance = {"claims": {}, "urls": {}}
    return {
        "schema_version": HUB_SCHEMA_VERSION,
        "project": str(lock.get("project") or root.name),
        "published_at": utc_now_iso(),
        "lock_hash": lock.get("lock_hash"),
        "run_id": lock.get("run_id"),
        "generated_at": lock.get("generated_at"),
        "pages": dict(sorted(pages.items())),
        "claims": dict(sorted(claims.items())),
        "reliance": {"claims": reliance.get("claims") or {}, "urls": reliance.get("urls") or {}},
    }


def _origin(root: Path) -> str:
    """Digest that is the same in every checkout of one project: its git remote and folder in the repo.

    Without a remote it is this machine and folder.
    """

    def git(*args: str) -> str:
        try:
            done = subprocess.run(  # nosec B603, B607
                ["git", "-C", str(root), *args], check=False, capture_output=True, text=True
            )
        except OSError:
            return ""
        return done.stdout.strip()

    remote = git("config", "--get", "remote.origin.url")
    if remote:
        # git@host:owner/repo.git, ssh://git@host/owner/repo and https://host/owner/repo are one repo.
        host_and_path = re.sub(r"^(\w+://)?([^@/]+@)?", "", remote).replace(":", "/", 1)
        identity = (
            f"{host_and_path.rstrip('/').removesuffix('.git').lower()}#{git('rev-parse', '--show-prefix')}"
        )
    else:
        identity = f"{platform.node()}:{root.resolve()}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def publish(root: Path, hub: Path, *, name: str | None = None) -> Path:
    """Write the project's summary into ``hub``; refuse to replace one from another repo."""
    summary = project_summary(root)
    summary["origin"] = _origin(root)
    if name:
        summary["project"] = name
    slug = _SAFE_NAME.sub("-", str(summary["project"])).strip("-.") or "project"
    target = hub / "projects" / f"{slug}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            published = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            published = None  # unreadable: nothing to protect
        owner = published.get("origin") if isinstance(published, dict) else None
        if owner and owner != summary["origin"]:
            raise HubError(
                f"{target} was published from another repo. Pass --name to publish under another name, "
                "or delete that file if this project moved"
            )
    target.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def load_hub(hub: Path) -> list[dict[str, Any]]:
    projects = []
    for path in sorted((hub / "projects").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            raise HubError(f"{path} is not valid JSON: {err}") from err
        if not isinstance(data, dict) or data.get("schema_version") != HUB_SCHEMA_VERSION:
            raise HubError(f"{path} is not a hub project summary (schema_version {HUB_SCHEMA_VERSION})")
        projects.append(data)
    return projects


def hub_report(projects: list[dict[str, Any]]) -> dict[str, Any]:
    """Pages locked at different versions, disputed claims, and reliance per URL."""
    by_url: dict[str, dict[str, str]] = {}
    by_claim: dict[str, dict[str, str]] = {}
    reliance: dict[str, list[dict[str, Any]]] = {}
    for project in projects:
        name = str(project.get("project"))
        for url, digest in (project.get("pages") or {}).items():
            by_url.setdefault(url, {})[name] = digest
        for claim_id, value_key in (project.get("claims") or {}).items():
            by_claim.setdefault(claim_id, {})[name] = value_key
        for url, refs in ((project.get("reliance") or {}).get("urls") or {}).items():
            reliance.setdefault(url, []).extend({"project": name, **ref} for ref in refs)
    shared = {url: owners for url, owners in by_url.items() if len(owners) > 1}
    drift = [
        {"url": url, "versions": owners}
        for url, owners in sorted(shared.items())
        if len(set(owners.values())) > 1
    ]
    disputed = [
        {"claim_id": claim_id, "values": owners}
        for claim_id, owners in sorted(by_claim.items())
        if len(owners) > 1 and len(set(owners.values())) > 1
    ]
    return {
        "schema_version": HUB_SCHEMA_VERSION,
        "projects": [
            {
                "project": p.get("project"),
                "published_at": p.get("published_at"),
                "lock_hash": p.get("lock_hash"),
                "pages": len(p.get("pages") or {}),
                "claims": len(p.get("claims") or {}),
            }
            for p in projects
        ],
        "shared_pages": len(shared),
        "page_drift": drift,
        "claim_disputes": disputed,
        "reliance": dict(sorted(reliance.items())),
    }


def _print_report(report: dict[str, Any]) -> None:
    print(f"{len(report['projects'])} projects, {report['shared_pages']} pages locked by more than one")
    for project in report["projects"]:
        print(f"  {project['project']}: {project['pages']} pages, published {project['published_at']}")
    if report["page_drift"]:
        print(f"\n{len(report['page_drift'])} shared pages locked at different versions:")
        for item in report["page_drift"][:50]:
            print(f"  {item['url']}")
            for name, digest in sorted(item["versions"].items()):
                print(f"    {name}: {digest[:12]}")
    if report["claim_disputes"]:
        print(f"\n{len(report['claim_disputes'])} claims with different values across projects")
    relied = {url: refs for url, refs in report["reliance"].items() if refs}
    if relied:
        print(f"\nOutputs relying on {len(relied)} pages:")
        for url, refs in list(relied.items())[:50]:
            files = sorted({f"{ref['project']}:{ref.get('file')}" for ref in refs})
            print(f"  {url}: {', '.join(files)}")


def run_hub_cli(argv: list[str] | None = None) -> int:
    from .project import ProjectError, find_project_root

    parser = argparse.ArgumentParser(
        prog="docpull hub", description="Share locks across repos and agents through a directory"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    pub = sub.add_parser("publish", help="Write this project's lock summary into the hub")
    pub.add_argument("hub", type=Path, help="Hub directory (for example a shared git checkout)")
    pub.add_argument("--name", help="Project name in the hub (default: the lock's project)")
    rep = sub.add_parser("report", help="Drift, disputed claims and reliance across hub projects")
    rep.add_argument("hub", type=Path)
    rep.add_argument("--json", action="store_true", dest="json_output")
    rep.add_argument(
        "--fail-on-drift", action="store_true", help="Exit 1 when shared pages or claims disagree"
    )
    args = parser.parse_args(argv)
    try:
        if args.action == "publish":
            target = publish(find_project_root(Path.cwd()), args.hub, name=args.name)
            print(f"Published to {target}")
            return 0
        report = hub_report(load_hub(args.hub))
    except (HubError, ProjectError) as err:
        print(f"docpull hub: {err}", file=sys.stderr)
        return 2
    if args.json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_report(report)
    if args.fail_on_drift and (report["page_drift"] or report["claim_disputes"]):
        return 1
    return 0


__all__ = ["HubError", "hub_report", "load_hub", "project_summary", "publish", "run_hub_cli"]
