"""Property test: random command sequences against the real project sync and lock code.

Hypothesis drives ``sync``, scoped and dry-run syncs, ``remove``/``add``, ``export``
and frozen ``install`` through ``tests/offline_site.py`` while pages publish new
versions or start answering errors. After every step it checks the lock contract:

- a sync never drops a still-live locked page (only a 404/410 or a removed source may);
- scoped and dry-run syncs, export and frozen install never move the pin;
- frozen install never writes ``docpull.yaml`` or the lock;
- the locked run exists, holds documents for every source the lock names, and
  ``docpull.yaml`` always parses.

The default profile runs about 40 sequences so the normal suite stays fast. Set
``HYPOTHESIS_PROFILE=deep`` for 500.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from docpull import project
from docpull.project import ProjectError
from tests.offline_site import edit_config, install_site, lock, make_project, page, run_urls

BASE = {"a": "https://a.example.com/", "b": "https://b.example.com/"}
URLS = [url + suffix for url in BASE.values() for suffix in ("", "1", "2")]
GONE = (404, 410)
LOCK = ".docpull/context.lock.json"

_COMMON: dict[str, Any] = {
    "deadline": None,
    "database": None,
    "phases": [Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink],
    "stateful_step_count": 10,
    "suppress_health_check": list(HealthCheck),
}
settings.register_profile("docpull-ci", max_examples=40, **_COMMON)
settings.register_profile("deep", max_examples=500, **_COMMON)
PROFILE = settings.get_profile("deep" if os.environ.get("HYPOTHESIS_PROFILE") == "deep" else "docpull-ci")


def _owner(url: str) -> str:
    return next(name for name, base in BASE.items() if url.startswith(base))


def _discover(root: Path, name: str) -> None:
    def change(config: dict[str, Any]) -> None:
        for source in config["sources"]:
            if source["name"] == name:
                source["discovered_urls"] = [source["url"] + "1", source["url"] + "2"]

    edit_config(root, change)


class SyncMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.mp = pytest.MonkeyPatch()
        self.root = Path(tempfile.mkdtemp(prefix="docpull-sync-prop-"))
        self.site = install_site(self.mp)
        self.mp.chdir(self.root)
        self.ver = dict.fromkeys(URLS, 0)
        self.down: dict[str, int] = {}
        self.n = 0
        for url in URLS:
            self.site[url] = self.body(url)
        make_project(self.root, **BASE)
        for name in BASE:
            _discover(self.root, name)

    def teardown(self) -> None:
        self.mp.undo()
        shutil.rmtree(self.root, ignore_errors=True)

    # Helpers

    def body(self, url: str) -> str:
        return page(f"fact{self.ver[url]} for {url}", url[-9:])

    def names(self) -> set[str]:
        return {source.name for source in project.load_project_config(self.root).sources}

    def lock_bytes(self) -> bytes | None:
        path = self.root / LOCK
        return path.read_bytes() if path.exists() else None

    def locked(self) -> tuple[str | None, set[str]]:
        if not (self.root / LOCK).exists():
            return None, set()
        run_id = lock(self.root)["run_id"]
        return run_id, set(run_urls(self.root, run_id))

    def run(self, fn: Any) -> tuple[Any, str | None, str | None, set[str], set[str]]:
        before_id, before = self.locked()
        self.n += 1
        try:
            out = fn(f"r{self.n}")
        except ProjectError as err:
            out = err
        after_id, after = self.locked()
        return out, before_id, after_id, before, after

    def sync_keeps_live_pages(self, out: Any, before: set[str], after: set[str]) -> None:
        gone = {url for url, code in self.down.items() if code in GONE}
        names = self.names()
        live = {url for url in before if _owner(url) in names}
        lost = live - after - gone
        status = out if isinstance(out, ProjectError) else out.get("status")
        assert not lost, f"lock lost {sorted(lost)}; down={self.down}; out={status}"

    # Every sequence starts from a pinned lock, so the budget goes to what breaks it.

    @initialize()
    def first_sync(self) -> None:
        self.sync()

    # Site changes

    @rule(url=st.sampled_from(URLS), code=st.sampled_from([401, 403, 404, 410, 429, 500, 503]))
    def break_page(self, url: str, code: int) -> None:
        self.site[url] = code
        self.down[url] = code

    @rule(url=st.sampled_from(URLS), code=st.sampled_from([401, 403, 429, 503]))
    def outage_sync(self, url: str, code: int) -> None:
        """A page stops serving but still exists, and a sync runs during the outage."""
        self.break_page(url, code)
        self.sync()

    @rule(url=st.sampled_from(URLS))
    def publish(self, url: str) -> None:
        self.ver[url] += 1
        self.site[url] = self.body(url)
        self.down.pop(url, None)

    # Commands

    @rule()
    def sync(self) -> None:
        out, _, _, before, after = self.run(lambda r: project.sync_project(root=self.root, run_id=r))
        self.sync_keeps_live_pages(out, before, after)

    @precondition(lambda self: bool(self.names()))
    @rule(data=st.data())
    def scoped(self, data: st.DataObject) -> None:
        name = data.draw(st.sampled_from(sorted(self.names())))
        out, before_id, after_id, before, after = self.run(
            lambda r: project.sync_project(root=self.root, run_id=r, source_name=name)
        )
        self.sync_keeps_live_pages(out, before, after)
        assert after_id == before_id, "a scoped sync moved the pin"

    @rule()
    def dry(self) -> None:
        out, before_id, after_id, before, after = self.run(
            lambda r: project.sync_project(root=self.root, run_id=r, dry_run=True)
        )
        self.sync_keeps_live_pages(out, before, after)
        assert after_id == before_id, "a dry run moved the pin"

    @precondition(lambda self: bool(self.names()))
    @rule(data=st.data())
    def remove_source(self, data: st.DataObject) -> None:
        name = data.draw(st.sampled_from(sorted(self.names())))
        files = (self.lock_bytes(), (self.root / "docpull.yaml").read_bytes())
        remaining = self.names() - {name}
        out, before_id, _, before, after = self.run(lambda r: project.remove_sources([name], root=self.root))
        if isinstance(out, ProjectError):
            # Allowed only when a remaining source has no locked pages to carry forward,
            # and then the refusal must leave both files alone.
            unpinned = {n for n in remaining if not any(_owner(url) == n for url in before)}
            assert before_id is None or unpinned, f"remove {name} failed: {out}"
            assert (self.lock_bytes(), (self.root / "docpull.yaml").read_bytes()) == files
            return
        assert name not in self.names()
        assert not any(_owner(url) == name for url in after), f"lock still pins removed source {name}"
        kept = {url for url in before if _owner(url) != name}
        assert kept <= after, f"remove {name} dropped other sources' pages {sorted(kept - after)}"

    @precondition(lambda self: self.names() != set(BASE))
    @rule(data=st.data())
    def add_source(self, data: st.DataObject) -> None:
        name = data.draw(st.sampled_from(sorted(set(BASE) - self.names())))
        before = self.lock_bytes()
        project.add_source(BASE[name], name=name, root=self.root)
        _discover(self.root, name)
        assert name in self.names()
        assert self.lock_bytes() == before, "add moved the lock"

    @precondition(lambda self: (self.root / LOCK).exists())
    @rule(fmt=st.sampled_from(["claude", "cursor", "openai"]))
    def export(self, fmt: str) -> None:
        before = lock(self.root)
        with contextlib.suppress(ProjectError):
            project.export_context_pack(target=fmt, root=self.root)
        after = lock(self.root)
        for key in ("run_id", "content_hashes", "source_urls", "sources"):
            assert after[key] == before[key], f"export {fmt} moved the pin ({key})"

    @precondition(lambda self: (self.root / LOCK).exists())
    @rule()
    def frozen(self) -> None:
        config = self.root / "docpull.yaml"
        before = (self.lock_bytes(), config.read_bytes())
        with contextlib.suppress(ProjectError):
            project.install_project(root=self.root, frozen=True)
        assert (self.lock_bytes(), config.read_bytes()) == before, "frozen install wrote the lock or config"

    # Invariants

    @invariant()
    def config_parses(self) -> None:
        project.load_project_config(self.root)

    @invariant()
    def lock_is_usable(self) -> None:
        if not (self.root / LOCK).exists():
            return
        payload = lock(self.root)
        run_dir = self.root / ".docpull/runs" / payload["run_id"]
        assert (run_dir / "documents.jsonl").exists(), f"lock points at missing run {payload['run_id']}"
        urls = set(run_urls(self.root, payload["run_id"]))
        named = {source["name"] for source in payload["sources"]}
        assert urls or not named, "lock names sources but points at an empty run"
        empty = {name for name in named if not any(_owner(url) == name for url in urls)}
        assert not empty, f"lock names sources {sorted(empty)} with no documents in run {payload['run_id']}"


SyncMachine.TestCase.settings = PROFILE
TestSyncProperties = SyncMachine.TestCase
